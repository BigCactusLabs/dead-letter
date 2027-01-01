//! Read-only Outlook `.pst` reader for dead-letter, on Microsoft's `outlook-pst`.
//!
//! The archive is untrusted. It is opened for reading only, every list has a
//! limit, and nothing that an attachment merely points to is ever followed.
//! Malformed input can still panic or exhaust memory in the upstream parser, so
//! `dead_letter` loads this module only inside a disposable worker process.
//!
//! `outlook-pst` checks and opens the archive, its folders and its tables. The
//! module `raw` reads the properties of messages and attachments, so that nothing
//! of them is loaded before its size fits the limits.
//!
//! [`inspect`] and [`extract`] are plain Rust. The Python functions wrap them
//! and exist only with the `pyo3` feature.

use std::{
    collections::HashSet,
    fmt,
    fs::File,
    io::{self, Read},
    marker::PhantomData,
    path::Path,
    rc::Rc,
};

use outlook_pst::{
    ltp::{
        heap::HeapId,
        prop_context::PropertyValue,
        prop_type::PropertyType,
        table_context::{TableColumnDescriptor, TableContext, TableContextInfo, TableRowColumnValue, TableRowData},
    },
    messaging::{
        folder::Folder as PstFolder,
        store::{AnsiStore, Store, UnicodeStore},
    },
    ndb::{
        block_id::{AnsiBlockId, UnicodeBlockId},
        node_id::{NodeId, NodeIdType},
    },
    AnsiPstFile, PstFile, PstReader, UnicodePstFile,
};

#[cfg(test)]
mod fixture;
#[cfg(feature = "pyo3")]
mod python;
mod raw;

use raw::{Archive, DataBlocks, Node, Properties, ATTACH_DATA};

/// Folders nested deeper than this are not listed.
const MAX_FOLDER_DEPTH: usize = 64;
const MAX_NAME_CHARS: usize = 512;
/// A longer value in the list of a folder is not a name or a message class.
const MAX_LISTED_BYTES: usize = 64 * 1024;
const ANSI_HEADER_BYTES: usize = 512;
const UNICODE_HEADER_BYTES: usize = 564;

const ATTACH_BY_VALUE: i64 = 1;
const ATTACH_EMBEDDED_MESSAGE: i64 = 5;

const MESSAGE_CLASS: u16 = 0x001A;
const ATTACH_METHOD: u16 = 0x3705;
const ATTACH_SIZE: u16 = 0x0E20;

const CONTENTS_TABLE: u32 = 0x0E;
const ATTACHMENT_TABLE: u32 = 0x11;
const RECIPIENT_TABLE: u32 = 0x12;

/// Why an archive or message cannot be read. The text never quotes the input.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum PstError {
    /// An offline Exchange cache, not an archive.
    Ost,
    /// Not a PST file, or a version or encryption that is not supported.
    InvalidFormat,
    /// The structure is damaged, or the item does not exist.
    Unreadable,
    /// The properties of the message itself are over the byte limit.
    BudgetExceeded,
}

impl PstError {
    pub fn code(self) -> &'static str {
        match self {
            Self::Ost => "ost_unsupported",
            Self::InvalidFormat => "pst_invalid_format",
            Self::Unreadable => "pst_unreadable",
            Self::BudgetExceeded => "pst_budget_exceeded",
        }
    }
}

impl fmt::Display for PstError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.code())
    }
}

impl std::error::Error for PstError {}

impl From<io::Error> for PstError {
    fn from(_: io::Error) -> Self {
        Self::Unreadable
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Format {
    Unicode,
    Ansi,
}

impl Format {
    pub fn name(self) -> &'static str {
        match self {
            Self::Unicode => "unicode",
            Self::Ansi => "ansi",
        }
    }
}

/// The format that a file header declares ([MS-PST] 2.2.2.6).
pub fn check_header(header: &[u8]) -> Result<Format, PstError> {
    if header.get(..4) != Some(b"!BDN") {
        return Err(PstError::InvalidFormat);
    }
    let client = header.get(8..10).ok_or(PstError::InvalidFormat)?;
    if client == b"SO" {
        return Err(PstError::Ost);
    }
    let version = header
        .get(10..12)
        .map(|raw| u16::from_le_bytes([raw[0], raw[1]]))
        .ok_or(PstError::InvalidFormat)?;
    if matches!(version, 21 | 36) {
        return Err(PstError::Ost);
    }
    if client != b"SM" {
        return Err(PstError::InvalidFormat);
    }
    let (format, size, crypt_offset) = match version {
        14 | 15 => (Format::Ansi, ANSI_HEADER_BYTES, 461),
        23 => (Format::Unicode, UNICODE_HEADER_BYTES, 513),
        _ => return Err(PstError::InvalidFormat),
    };
    if header.get(crypt_offset) == Some(&0x10) {
        return Err(PstError::Ost);
    }
    if header.len() < size {
        return Err(PstError::InvalidFormat);
    }
    match header.get(crypt_offset) {
        Some(0..=2) => Ok(format),
        _ => Err(PstError::InvalidFormat),
    }
}

/// Text as stored: a string of an ANSI property stays in its unknown code page.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Text {
    Unicode(String),
    Bytes(Vec<u8>),
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Field {
    Text(Text),
    Int(i64),
    Bool(bool),
    Binary(Vec<u8>),
}

impl Field {
    /// The bytes of text or data.
    fn len(&self) -> usize {
        match self {
            Self::Text(Text::Unicode(text)) => text.len(),
            Self::Text(Text::Bytes(bytes)) | Self::Binary(bytes) => bytes.len(),
            Self::Int(_) | Self::Bool(_) => 0,
        }
    }

    fn int(&self) -> Option<i64> {
        match self {
            Self::Int(value) => Some(*value),
            _ => None,
        }
    }

    fn text(self) -> Option<Text> {
        match self {
            Self::Text(text) => Some(text),
            _ => None,
        }
    }
}

/// Only the kinds of value a mail property can have; any other one is no value.
fn field(value: &PropertyValue) -> Option<Field> {
    Some(match value {
        PropertyValue::Integer16(value) => Field::Int(i64::from(*value)),
        PropertyValue::Integer32(value) => Field::Int(i64::from(*value)),
        PropertyValue::Integer64(value) | PropertyValue::Time(value) => Field::Int(*value),
        PropertyValue::Boolean(value) => Field::Bool(*value),
        PropertyValue::String8(value) => Field::Text(Text::Bytes(value.buffer().to_vec())),
        PropertyValue::Unicode(value) => {
            Field::Text(Text::Unicode(String::from_utf16_lossy(value.buffer())))
        }
        PropertyValue::Binary(value) => Field::Binary(value.buffer().to_vec()),
        _ => return None,
    })
}

type Fields = Vec<(&'static str, Field)>;

/// The properties of a message that the Markdown conversion uses.
const MESSAGE_FIELDS: &[(u16, &str)] = &[
    (MESSAGE_CLASS, "message_class"),
    (0x3FFD, "codepage"),
    (0x3FDE, "internet_codepage"),
    (0x0037, "subject"),
    (0x0039, "submit_time"),
    (0x0E06, "delivery_time"),
    (0x007D, "transport_headers"),
    (0x0C1A, "sender_name"),
    (0x0C1E, "sender_address_type"),
    (0x0C1F, "sender_address"),
    (0x5D01, "sender_smtp_address"),
    (0x0042, "representing_name"),
    (0x0064, "representing_address_type"),
    (0x0065, "representing_address"),
    (0x5D02, "representing_smtp_address"),
    (0x0E04, "display_to"),
    (0x0E03, "display_cc"),
    (0x0E02, "display_bcc"),
    (0x1035, "message_id"),
    (0x1042, "in_reply_to"),
    (0x1039, "references"),
    (0x1000, "text_body"),
    (0x1013, "html_body"),
    (0x1009, "rtf_compressed"),
];

const RECIPIENT_FIELDS: &[(u16, &str)] = &[
    (0x0C15, "kind"),
    (0x3001, "name"),
    (0x3002, "address_type"),
    (0x3003, "address"),
    (0x39FE, "smtp_address"),
];

/// All names of an attachment. An attachment that is only listed has no other property read.
const ATTACHMENT_NAMES: &[(u16, &str)] =
    &[(0x3707, "long_filename"), (0x3704, "short_filename"), (0x3001, "display_name"), (0x3703, "extension")];

/// Without the path of a linked file (0x3708, 0x370D): it is never read out.
const ATTACHMENT_FIELDS: &[(u16, &str)] = &[
    (0x3707, "long_filename"),
    (0x3704, "short_filename"),
    (0x3001, "display_name"),
    (0x3703, "extension"),
    (0x370E, "mime_tag"),
    (0x3712, "content_id"),
    (0x7FFE, "hidden"),
    (ATTACH_SIZE, "size"),
];

/// Cumulative limits for one message and everything embedded in it.
#[derive(Clone, Copy, Debug)]
pub struct Limits {
    pub max_bytes: usize,
    pub max_parts: usize,
    pub max_depth: usize,
    pub max_embedded: usize,
}

/// What one message has used of its limits. Everything is charged before it is loaded.
struct Budget {
    limits: Limits,
    bytes: usize,
    parts: usize,
    embedded: usize,
}

impl Budget {
    fn new(limits: Limits) -> Self {
        Self { limits, bytes: 0, parts: 0, embedded: 0 }
    }

    /// For one value of a list.
    fn of_listed_value() -> Self {
        Self::new(Limits { max_bytes: MAX_LISTED_BYTES, max_parts: 0, max_depth: 0, max_embedded: 0 })
    }

    /// For the raw heap of a listed folder's contents table.
    fn of_listed_table() -> Self {
        Self::new(Limits { max_bytes: 64 * 1024 * 1024, max_parts: 0, max_depth: 0, max_embedded: 0 })
    }

    fn charge(&mut self, count: usize) -> Result<(), PstError> {
        let total = self.bytes.saturating_add(count);
        if total > self.limits.max_bytes {
            return Err(PstError::BudgetExceeded);
        }
        self.bytes = total;
        Ok(())
    }

    /// How many more bytes the message may have.
    fn remaining(&self) -> usize {
        self.limits.max_bytes.saturating_sub(self.bytes)
    }

    fn take_part(&mut self) -> bool {
        let allowed = self.parts < self.limits.max_parts;
        self.parts += usize::from(allowed);
        allowed
    }
}

#[derive(Debug, Default)]
pub struct Attachment {
    /// `PidTagAttachMethod`, as the attachment itself and its row say; 0 when they
    /// do not agree, and then nothing is read.
    pub method: i64,
    pub fields: Fields,
    /// The file, only for an attachment stored by value.
    pub data: Option<Vec<u8>>,
    pub embedded: Option<Box<Message>>,
}

#[derive(Debug, Default)]
pub struct Message {
    pub fields: Fields,
    pub recipients: Vec<Fields>,
    pub attachments: Vec<Attachment>,
    /// An attached message over the limits on depth or number was left out.
    pub embedded_limit_exceeded: bool,
    /// Recipients or file contents over the other limits were left out.
    pub budget_exceeded: bool,
    /// A damaged recipient, attachment or attached message was left out.
    pub unreadable_parts: bool,
}

impl Message {
    /// Say why a part of the message is not in it.
    fn left_out(&mut self, error: PstError) {
        if error == PstError::BudgetExceeded {
            self.budget_exceeded = true;
        } else {
            self.unreadable_parts = true;
        }
    }
}

/// What differs between the Unicode and the ANSI types of `outlook-pst`.
trait Flavor {
    type Store: Store;
    const WIDE: bool;

    fn open(reader: Box<dyn PstReader>) -> io::Result<Rc<Self::Store>>;
    /// The data blocks of the archive at `path`.
    fn data_blocks(path: &Path) -> io::Result<DataBlocks>;

    fn archive(path: &Path) -> Result<Archive, PstError> {
        Archive::new(path, Self::WIDE, Self::data_blocks(path)?)
    }
}

macro_rules! flavor {
    ($name:ident, $wide:literal, $file:ty, $store:ty, $id:ty, $integer:ty) => {
        struct $name;

        impl Flavor for $name {
            type Store = $store;
            const WIDE: bool = $wide;

            fn open(reader: Box<dyn PstReader>) -> io::Result<Rc<Self::Store>> {
                <$store>::read(Rc::new(<$file>::read_from(reader)?))
            }

            fn data_blocks(path: &Path) -> io::Result<DataBlocks> {
                let file = <$file>::read_from(Box::new(File::open(path)?))?;
                Ok(Box::new(move |block| {
                    let block = <$integer>::try_from(block)
                        .map_err(|_| io::Error::from(io::ErrorKind::InvalidData))?;
                    file.read_block(<$id>::from(block))
                }))
            }
        }
    };
}

flavor!(UnicodeFlavor, true, UnicodePstFile, UnicodeStore, UnicodeBlockId, u64);
flavor!(AnsiFlavor, false, AnsiPstFile, AnsiStore, AnsiBlockId, u32);

/// Check the archive at `path`, which is never opened for writing.
///
/// `UnicodePstFile::open` would also take a write handle, so files are opened
/// here and only handed over as readers.
fn open_format(path: &Path) -> Result<Format, PstError> {
    let mut header = Vec::with_capacity(UNICODE_HEADER_BYTES);
    let file = File::open(path)?;
    if !file.metadata()?.is_file() {
        return Err(PstError::InvalidFormat);
    }
    file.take(UNICODE_HEADER_BYTES as u64).read_to_end(&mut header)?;
    check_header(&header)
}

// --- Listing -----------------------------------------------------------------

#[derive(Debug)]
pub struct Folder {
    pub node_id: u32,
    /// The folder that holds this one, which is listed before it; None for the first.
    pub parent: Option<u32>,
    /// Display names from the top of the mail folders; empty for that folder itself.
    pub path: Vec<String>,
    pub content_count: i64,
}

#[derive(Debug)]
pub struct Item {
    pub node_id: u32,
    /// Index in `Inspection::folders`.
    pub folder: usize,
    /// Empty when the list has no class for the item, None when it cannot be read.
    pub message_class: Option<String>,
    pub subject: String,
    pub size: i64,
}

#[derive(Debug)]
pub struct Inspection {
    pub format: Format,
    pub store_name: String,
    pub folders: Vec<Folder>,
    pub items: Vec<Item>,
    /// A limit left out folders or items.
    pub truncated: bool,
    /// Folders that exist but cannot be read.
    pub unreadable_folders: usize,
}

/// Text for a list: a code page is not known there, so bytes read as Latin-1.
fn listed_text(text: Text) -> String {
    let text = match text {
        Text::Unicode(text) => text,
        Text::Bytes(bytes) => bytes.into_iter().map(char::from).collect(),
    };
    text.chars().filter(|c| *c != '\0').take(MAX_NAME_CHARS).collect()
}

/// A subject without the mark and length that can precede it ([MS-PST] 2.5.3.1.1.1).
fn listed_subject(text: Text) -> String {
    let subject = listed_text(text);
    match subject.strip_prefix('\u{1}') {
        Some(rest) => rest.chars().skip(1).collect(),
        None => subject,
    }
}

/// The wanted columns of a listed folder's contents table.
struct Columns<'a> {
    table: &'a dyn TableContext,
    archive: &'a Archive,
    /// The raw heap of the table, so variable-width heap cells are charged before copying.
    heap: raw::Heap,
    /// The subnodes of the table, which hold its long values.
    subnodes: u64,
    columns: Vec<(TableColumnDescriptor, TableContextInfo)>,
}

impl<'a> Columns<'a> {
    /// `TableRowData::columns` reads all columns or none. To read one without the
    /// others, each gets a description of the same row in which it is the only one.
    fn new(
        table: &'a dyn TableContext,
        archive: &'a Archive,
        node: Node,
        wanted: &[&[(u16, &str)]],
    ) -> Result<Self, PstError> {
        let heap = archive.heap(node.data, &mut Budget::of_listed_table())?;
        let info = table.context();
        let mut columns = Vec::new();
        for column in info.columns() {
            if wanted.iter().any(|ids| ids.iter().any(|(id, _)| *id == column.prop_id())) {
                let only = TableContextInfo::new(
                    info.end_4byte_values(),
                    info.end_2byte_values(),
                    info.end_1byte_values(),
                    info.end_existence_bitmap(),
                    HeapId::default(),
                    None,
                    vec![*column; info.columns().len()],
                )
                .map_err(|_| PstError::Unreadable)?;
                columns.push((*column, only));
            }
        }
        Ok(Self { table, archive, heap, subnodes: node.subnodes, columns })
    }

    /// One value of a row; None when the row has none.
    fn value(&self, row: &TableRowData, id: u16, budget: &mut Budget) -> Result<Option<Field>, PstError> {
        let Some((column, only)) = self.columns.iter().find(|(column, _)| column.prop_id() == id) else {
            return Ok(None);
        };
        let kind = column.prop_type();
        match row.columns(only)?.into_iter().next().flatten() {
            None => Ok(None),
            // The value of an empty string or of empty data.
            Some(TableRowColumnValue::Heap(item)) if u32::from(item) == 0 => Ok(None),
            Some(TableRowColumnValue::Node(node)) => {
                self.archive.long_value(self.subnodes, u32::from(node), kind as u16, budget)
            }
            Some(TableRowColumnValue::Heap(item)) => {
                let bytes = self.heap.item(u32::from(item))?;
                budget.charge(bytes.len())?;
                if raw::is_stored(kind as u16) {
                    raw::decode(kind as u16, bytes.to_vec()).map(Some)
                } else {
                    Ok(None)
                }
            }
            // Fixed-width scalar in the row itself.
            Some(value) => Ok(field(&self.table.read_column(&value, kind)?)),
        }
    }

    /// Text column of a row: `Ok(None)` when absent, `Err` when damaged or present with a non-text type.
    fn text_value(&self, row: &TableRowData, id: u16, budget: &mut Budget) -> Result<Option<Text>, PstError> {
        let Some((column, only)) = self.columns.iter().find(|(column, _)| column.prop_id() == id) else {
            return Ok(None);
        };
        let kind = column.prop_type();
        let Some(cell) = row.columns(only)?.into_iter().next().flatten() else {
            return Ok(None);
        };
        if !matches!(kind, PropertyType::String8 | PropertyType::Unicode) {
            return Err(PstError::Unreadable);
        }
        match cell {
            TableRowColumnValue::Heap(item) if u32::from(item) == 0 => Ok(Some(Text::Unicode(String::new()))),
            TableRowColumnValue::Node(node) => {
                match self.archive.long_value(self.subnodes, u32::from(node), kind as u16, budget)? {
                    Some(Field::Text(text)) => Ok(Some(text)),
                    _ => Err(PstError::Unreadable),
                }
            }
            TableRowColumnValue::Heap(item) => {
                let bytes = self.heap.item(u32::from(item))?;
                budget.charge(bytes.len())?;
                match raw::decode(kind as u16, bytes.to_vec())? {
                    Field::Text(text) => Ok(Some(text)),
                    _ => Err(PstError::Unreadable),
                }
            }
            TableRowColumnValue::Small(_) => Err(PstError::Unreadable),
        }
    }
}

fn find<'a>(fields: &'a Fields, name: &str) -> Option<&'a Field> {
    fields.iter().find_map(|(key, value)| (*key == name).then_some(value))
}

/// List the folders and items below the top of the mail folders, without opening any item.
pub fn inspect(path: &Path, max_folders: usize, max_items: usize) -> Result<Inspection, PstError> {
    let format = open_format(path)?;
    let reader = Box::new(File::open(path)?);
    let (store, archive): (Rc<dyn Store>, _) = match format {
        Format::Unicode => (UnicodeFlavor::open(reader)?, UnicodeFlavor::archive(path)?),
        Format::Ansi => (AnsiFlavor::open(reader)?, AnsiFlavor::archive(path)?),
    };
    let properties = store.properties();
    let top = properties.ipm_sub_tree_entry_id()?;
    let mut found = Inspection {
        format,
        store_name: properties.display_name().unwrap_or_default().chars().take(MAX_NAME_CHARS).collect(),
        folders: Vec::new(),
        items: Vec::new(),
        truncated: max_folders == 0,
        unreadable_folders: 0,
    };
    // Folders are counted when they are found, and each of these is then opened.
    let mut seen_folders = HashSet::from([u32::from(top.node_id())]);
    let mut seen_items = HashSet::new();
    // Depth first, in the order of the folder tables.
    let mut pending = if max_folders == 0 { Vec::new() } else { vec![(top, None::<(u32, Vec<String>)>)] };
    while let Some((entry, parent)) = pending.pop() {
        let folder = match store.open_folder(&entry) {
            Ok(folder) => folder,
            // Without the top folder there is nothing to list.
            Err(error) if parent.is_none() => return Err(error.into()),
            Err(_) => {
                found.unreadable_folders += 1;
                continue;
            }
        };
        let node_id = u32::from(entry.node_id());
        let (parent, path) = match parent {
            None => (None, Vec::new()),
            Some((parent, mut path)) => {
                path.push(
                    folder.properties().display_name().unwrap_or_default().chars()
                        .filter(|c| *c != '\0').take(MAX_NAME_CHARS).collect(),
                );
                (Some(parent), path)
            }
        };
        let content_count = i64::from(folder.properties().content_count().unwrap_or(0));
        let index = found.folders.len();
        found.folders.push(Folder { node_id, parent, path: path.clone(), content_count });
        match list_items(folder.as_ref(), &archive, index, max_items, &mut seen_items, &mut found) {
            Listed::All => {}
            Listed::Partly => found.unreadable_folders += 1,
            Listed::Limit => {
                // No item of any other folder would fit.
                found.truncated = true;
                break;
            }
        }

        let Some(table) = folder.hierarchy_table() else {
            if folder.properties().has_sub_folders().unwrap_or(false) {
                found.unreadable_folders += 1;
            }
            continue;
        };
        let mut children = Vec::new();
        for row in table.rows_matrix() {
            let child = NodeId::from(u32::from(row.id()));
            // Search folders only repeat items of the other ones. Each folder is
            // visited once, whatever cycle the tables describe.
            if !matches!(child.id_type(), Ok(NodeIdType::NormalFolder)) || seen_folders.contains(&u32::from(child)) {
                continue;
            }
            if path.len() >= MAX_FOLDER_DEPTH || seen_folders.len() >= max_folders {
                // Only this one and those after it: all that were counted are still listed.
                found.truncated = true;
                break;
            }
            seen_folders.insert(u32::from(child));
            children.push((properties.make_entry_id(child)?, Some((node_id, path.clone()))));
        }
        pending.extend(children.into_iter().rev());
    }
    Ok(found)
}

enum Listed {
    All,
    /// The table or the message class of an item cannot be read.
    Partly,
    /// There are more items than the limit allows.
    Limit,
}

/// Add the items of one folder.
fn list_items(
    folder: &dyn PstFolder,
    archive: &Archive,
    index: usize,
    max_items: usize,
    seen: &mut HashSet<u32>,
    found: &mut Inspection,
) -> Listed {
    const COLUMNS: &[(u16, &str)] = &[(MESSAGE_CLASS, "class"), (0x0037, "subject"), (0x0E08, "size")];
    let Some(table) = folder.contents_table() else {
        // A table that cannot be read is absent here, unlike an empty one.
        return if found.folders[index].content_count > 0 { Listed::Partly } else { Listed::All };
    };
    let Ok(node) = archive.node(found.folders[index].node_id & !0x1F | CONTENTS_TABLE) else {
        return Listed::Partly;
    };
    let Ok(columns) = Columns::new(table.as_ref(), archive, node, &[COLUMNS]) else {
        return Listed::Partly;
    };
    let mut listed = Listed::All;
    for row in table.rows_matrix() {
        let node = NodeId::from(u32::from(row.id()));
        if !matches!(node.id_type(), Ok(NodeIdType::NormalMessage)) || !seen.insert(u32::from(node)) {
            continue;
        }
        if found.items.len() >= max_items {
            return Listed::Limit;
        }
        let value = |id| columns.value(row, id, &mut Budget::of_listed_value());
        // Only the class matters for what is done with the item. Without it, the
        // item itself still tells, so a damaged subject or size is no reason to
        // lose the class, and a damaged or non-text class is not the same as none.
        let message_class = match columns.text_value(row, MESSAGE_CLASS, &mut Budget::of_listed_value()) {
            Ok(class) => Some(class.map(listed_text).unwrap_or_default()),
            Err(_) => {
                listed = Listed::Partly;
                None
            }
        };
        found.items.push(Item {
            node_id: u32::from(node),
            folder: index,
            message_class,
            subject: value(0x0037).ok().flatten().and_then(Field::text).map(listed_subject).unwrap_or_default(),
            size: value(0x0E08).ok().flatten().and_then(|size| size.int()).unwrap_or(0),
        });
    }
    listed
}

// --- One message -------------------------------------------------------------

/// Read one message with its recipients and attachments.
pub fn extract(path: &Path, node_id: u32, limits: Limits) -> Result<Message, PstError> {
    let node = NodeId::from(node_id);
    if !matches!(node.id_type(), Ok(NodeIdType::NormalMessage)) {
        return Err(PstError::Unreadable);
    }
    match open_format(path)? {
        Format::Unicode => Extraction::<UnicodeFlavor>::run(path, node, limits),
        Format::Ansi => Extraction::<AnsiFlavor>::run(path, node, limits),
    }
}

/// The item that is extracted, with everything that is attached to it.
struct Extraction<F> {
    archive: Rc<Archive>,
    budget: Budget,
    flavor: PhantomData<F>,
}

impl<F: Flavor> Extraction<F> {
    fn run(path: &Path, item: NodeId, limits: Limits) -> Result<Message, PstError> {
        let archive = Rc::new(F::archive(path)?);
        let node = archive.node(u32::from(item))?;
        let mut extraction = Self { archive, budget: Budget::new(limits), flavor: PhantomData };
        extraction.message(node, 0)
    }

    /// The `wanted` properties of a list, in that order.
    fn fields(&mut self, list: &Properties, wanted: &[(u16, &'static str)]) -> Result<Fields, PstError> {
        let mut fields = Fields::new();
        for (id, name) in wanted {
            fields.extend(self.archive.property(list, *id, &mut self.budget)?.map(|value| (*name, value)));
        }
        Ok(fields)
    }

    /// Read the message at `node`, with all tables and attachments bounded by `self.budget`.
    fn message(&mut self, node: Node, depth: usize) -> Result<Message, PstError> {
        let archive = self.archive.clone();
        let list = archive.properties(node, &mut self.budget)?;
        if list.has_non_text(MESSAGE_CLASS) {
            return Err(PstError::Unreadable);
        }
        let mut found = Message { fields: self.fields(&list, MESSAGE_FIELDS)?, ..Default::default() };
        drop(list);

        if let Some(table_node) = archive.subnode_of_type(node.subnodes, ATTACHMENT_TABLE)? {
            let table = archive.table(table_node, &mut self.budget)?;
            for row in table.rows() {
                if !self.budget.take_part() {
                    found.budget_exceeded = true;
                    break;
                }
                match self.attachment(node, &table, row, depth, &mut found) {
                    Ok(Some(attachment)) => found.attachments.push(attachment),
                    Ok(None) => {}
                    Err(error) => found.left_out(error),
                }
            }
        }

        // Last, because the names of the recipients are also in the message itself.
        if let Some(table_node) = archive.subnode_of_type(node.subnodes, RECIPIENT_TABLE)? {
            let table = archive.table(table_node, &mut self.budget)?;
            for row in table.rows() {
                let fields = if self.budget.take_part() {
                    table.fields(&archive, row, RECIPIENT_FIELDS, &mut self.budget)
                } else {
                    Err(PstError::BudgetExceeded)
                };
                match fields {
                    Ok(fields) => found.recipients.push(fields),
                    Err(PstError::BudgetExceeded) => {
                        // Part of a list would pass for all of it.
                        found.recipients.clear();
                        found.budget_exceeded = true;
                        break;
                    }
                    Err(_) => found.unreadable_parts = true,
                }
            }
        }
        Ok(found)
    }

    /// Read one attachment; `Ok(None)` when a limit on attached messages leaves it out.
    fn attachment(
        &mut self,
        node: Node,
        table: &raw::Table,
        row: &[u8],
        depth: usize,
        found: &mut Message,
    ) -> Result<Option<Attachment>, PstError> {
        let archive = self.archive.clone();
        let listed_method = table.value(&archive, row, ATTACH_METHOD, &mut self.budget)?.and_then(|value| value.int());
        let fields = table.fields(&archive, row, ATTACHMENT_FIELDS, &mut self.budget)?;
        let mut result = Attachment { fields, ..Default::default() };

        // Before anything of the attachment is loaded or followed, the attachment
        // itself has to say how it is stored, and its row must not say otherwise.
        let (list, method) = match self.attachment_method(node, table.row_id(row)?) {
            Ok((list, method)) if listed_method.is_none_or(|listed| listed == method) => (list, method),
            Ok(_) => {
                found.unreadable_parts = true;
                return Ok(Some(result));
            }
            Err(error) => {
                found.left_out(error);
                return Ok(Some(result));
            }
        };
        result.method = method;
        let has_contents = matches!(method, ATTACH_BY_VALUE | ATTACH_EMBEDDED_MESSAGE);
        let missing = |(_, name): &&(u16, &'static str)| {
            find(&result.fields, name).is_none_or(|value| matches!(value, Field::Text(_)) && value.len() == 0)
        };
        // Linked files and OLE objects are only listed: of those, nothing but a name
        // that the row does not have is read.
        let wanted: Vec<_> = if method == ATTACH_BY_VALUE {
            ATTACHMENT_FIELDS.to_vec()
        } else {
            ATTACHMENT_NAMES.iter().filter(missing).copied().collect()
        };
        match self.fields(&list, &wanted) {
            Ok(own) => {
                result.fields.retain(|(name, _)| find(&own, name).is_none());
                result.fields.extend(own);
            }
            Err(error) => {
                found.left_out(error);
                return Ok(Some(result));
            }
        }
        if !has_contents {
            return Ok(Some(result));
        }

        // Both sizes, as far as they are there. What is loaded is measured anyway.
        let sizes = [
            table.value(&archive, row, ATTACH_SIZE, &mut self.budget)?,
            self.archive.property(&list, ATTACH_SIZE, &mut self.budget)?,
        ];
        let sizes = sizes.iter().flatten().filter_map(Field::int);
        if sizes.clone().any(|size| size < 0) {
            found.unreadable_parts = true;
            return Ok((method == ATTACH_BY_VALUE).then_some(result));
        }
        if method == ATTACH_EMBEDDED_MESSAGE {
            let limits = self.budget.limits;
            if depth >= limits.max_depth || self.budget.embedded >= limits.max_embedded {
                found.embedded_limit_exceeded = true;
                return Ok(None);
            }
            self.budget.embedded += 1;
            let inner = self.attached_node(&list, node)?;
            result.embedded = Some(Box::new(self.message(inner, depth + 1)?));
            return Ok(Some(result));
        }
        let room = self.budget.remaining();
        if sizes.clone().any(|size| usize::try_from(size).map_or(true, |size| size > room)) {
            found.budget_exceeded = true;
            return Ok(Some(result));
        }
        match self.archive.property(&list, ATTACH_DATA, &mut self.budget) {
            Ok(Some(Field::Binary(data))) => result.data = Some(data),
            Ok(None) if list.is_empty_binary(ATTACH_DATA) => result.data = Some(Vec::new()),
            Ok(_) => found.unreadable_parts = true,
            Err(error) => found.left_out(error),
        }
        Ok(Some(result))
    }

    /// The properties of the attachment `id` of the message `outer`, and its method.
    fn attachment_method(&mut self, outer: Node, id: u32) -> Result<(Properties, i64), PstError> {
        let node = self.archive.subnode(outer.subnodes, id)?.ok_or(PstError::Unreadable)?;
        let list = self.archive.properties(node, &mut self.budget)?;
        let method = self.archive.property(&list, ATTACH_METHOD, &mut self.budget)?;
        let method = method.and_then(|value| value.int()).ok_or(PstError::Unreadable)?;
        Ok((list, method))
    }

    /// The node of the message that the attachment `list` of the message `outer` holds.
    fn attached_node(&self, list: &Properties, outer: Node) -> Result<Node, PstError> {
        let inner = list.attached_message()?;
        // Among the subnodes of the attachment, or where `outlook-pst` expects it.
        for tree in [list.node().subnodes, outer.subnodes] {
            if let Some(node) = self.archive.subnode(tree, inner)? {
                return Ok(node);
            }
        }
        Err(PstError::Unreadable)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::fixture::{text, Archive as TestFile, File as Attached, Mail, Value, Writer, TOP_FOLDER};
    use std::path::PathBuf;

    const LIMITS: Limits =
        Limits { max_bytes: 1 << 20, max_parts: 64, max_depth: 3, max_embedded: 16 };
    const BOTH: [bool; 2] = [true, false];
    const CLASS: u16 = MESSAGE_CLASS;
    const NAME: u16 = 0x3707;

    fn header(client: &[u8; 2], version: u16, crypt: u8) -> Vec<u8> {
        let mut data = vec![0; UNICODE_HEADER_BYTES];
        data[..4].copy_from_slice(b"!BDN");
        data[8..10].copy_from_slice(client);
        data[10..12].copy_from_slice(&version.to_le_bytes());
        data[if version < 20 { 461 } else { 513 }] = crypt;
        data
    }

    fn empty_pst() -> PathBuf {
        Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/data/Empty.pst")
    }

    fn mail(files: Vec<Attached>) -> Mail {
        Mail { fields: vec![(CLASS, text("IPM.Note")), (0x0037, text("Hi"))], files, ..Default::default() }
    }

    /// An attachment whose row and property list declare the methods `row` and `own`.
    fn attached(row: i32, own: i32, mut more: Vec<(u16, Value)>) -> Attached {
        more.push((ATTACH_METHOD, Value::Int(own)));
        Attached {
            row: vec![(ATTACH_METHOD, Value::Int(row)), (NAME, text("a.bin"))],
            own: more,
            message: None,
            keep_duplicates: false,
        }
    }

    fn data(size: usize) -> (u16, Value) {
        (ATTACH_DATA, Value::Data((0..size).map(|at| at as u8).collect()))
    }

    fn read(wide: bool, message: &Mail, limits: Limits) -> Result<Message, PstError> {
        let mut writer = Writer::new(wide);
        let node = writer.mail(TOP_FOLDER, Vec::new(), message);
        extract(&writer.write("message.pst"), node, limits)
    }

    fn value(name: &str, fields: &Fields) -> Option<String> {
        match find(fields, name) {
            Some(Field::Text(Text::Unicode(text))) => Some(text.clone()),
            _ => None,
        }
    }

    #[test]
    fn header_formats() {
        assert_eq!(check_header(&header(b"SM", 23, 1)), Ok(Format::Unicode));
        assert_eq!(check_header(&header(b"SM", 14, 0)), Ok(Format::Ansi));
        assert_eq!(check_header(&header(b"SM", 15, 2)), Ok(Format::Ansi));
    }

    #[test]
    fn header_refuses_ost() {
        for data in [
            header(b"SM", 36, 1),
            header(b"SM", 21, 1),
            header(b"SO", 23, 1),
            header(b"SM", 23, 0x10),
            header(b"SM", 14, 0x10),
            header(b"SM", 36, 1)[..12].to_vec(),
            header(b"SO", 23, 1)[..10].to_vec(),
            header(b"SM", 14, 0x10)[..462].to_vec(),
            header(b"SM", 23, 0x10)[..514].to_vec(),
        ] {
            assert_eq!(check_header(&data), Err(PstError::Ost));
        }
    }

    #[test]
    fn header_refuses_anything_else() {
        let mut magic = header(b"SM", 23, 1);
        magic[0] = b'?';
        for data in [
            magic,
            header(b"XX", 23, 1),
            header(b"SM", 99, 1),
            header(b"SM", 23, 7),
            header(b"SM", 15, 7),
            header(b"SM", 23, 1)[..9].to_vec(),
            Vec::new(),
        ] {
            assert_eq!(check_header(&data), Err(PstError::InvalidFormat));
        }
    }

    #[test]
    fn header_has_to_be_complete() {
        for (version, size, complete) in [
            (14, 462, false), (15, 511, false), (14, 512, true), (15, 514, true),
            (23, 512, false), (23, 514, false), (23, 520, false), (23, 563, false), (23, 564, true),
        ] {
            let data = header(b"SM", version, 1);
            assert_eq!(check_header(&data[..size]).is_ok(), complete, "{version} {size}");
            let file = TestFile::new("cut.pst", &data[..size]);
            let expected = if complete { PstError::Unreadable } else { PstError::InvalidFormat };
            assert_eq!(inspect(&file, 10, 10).unwrap_err(), expected);
        }
    }

    #[test]
    fn error_codes_are_fixed_text() {
        assert_eq!(PstError::Ost.to_string(), "ost_unsupported");
        let io = io::Error::other("private text from the archive");
        assert_eq!(PstError::from(io).to_string(), "pst_unreadable");
    }

    #[test]
    fn a_valid_header_without_a_body_is_unreadable() {
        for version in [14, 23] {
            let file = TestFile::new("header.pst", &header(b"SM", version, 1));
            assert_eq!(inspect(&file, 10, 10).unwrap_err(), PstError::Unreadable);
            assert_eq!(extract(&file, 0x200024, LIMITS).unwrap_err(), PstError::Unreadable);
        }
    }

    #[test]
    fn inspects_the_empty_archive_without_changing_it() {
        let before = std::fs::read(empty_pst()).unwrap();
        let found = inspect(&empty_pst(), 100, 100).unwrap();
        assert_eq!(found.format, Format::Unicode);
        assert!(!found.truncated && found.items.is_empty());
        assert_eq!(found.unreadable_folders, 0);
        assert!(found.folders[0].path.is_empty() && found.folders[0].parent.is_none());
        assert!(found.folders.iter().skip(1).all(|folder| !folder.path.is_empty() && folder.parent.is_some()));
        assert_eq!(std::fs::read(empty_pst()).unwrap(), before);
    }

    #[test]
    fn works_on_a_file_that_cannot_be_written() {
        let file = TestFile::new("read-only.pst", &std::fs::read(empty_pst()).unwrap());
        let mut permissions = std::fs::metadata(&*file).unwrap().permissions();
        permissions.set_readonly(true);
        std::fs::set_permissions(&*file, permissions).unwrap();
        assert!(inspect(&file, 100, 100).is_ok());
    }

    #[test]
    fn only_messages_are_extracted() {
        // A folder, then a message that does not exist.
        for node in [0x122, 0x200024] {
            assert_eq!(extract(&empty_pst(), node, LIMITS).unwrap_err(), PstError::Unreadable);
        }
    }

    #[test]
    fn listed_names_and_subjects() {
        assert_eq!(listed_text(Text::Bytes(b"caf\xe9\0".to_vec())), "café");
        assert_eq!(listed_subject(Text::Unicode("\u{1}\u{4}RE: Hi".into())), "RE: Hi");
        assert_eq!(listed_text(Text::Unicode("x".repeat(9_000))).len(), MAX_NAME_CHARS);
    }

    #[test]
    fn budget_is_cumulative() {
        let mut budget = Budget::new(Limits { max_bytes: 10, max_parts: 1, max_depth: 0, max_embedded: 0 });
        assert!(budget.charge(6).is_ok() && budget.charge(6).is_err() && budget.charge(4).is_ok());
        assert!(budget.take_part() && !budget.take_part());
        assert!(budget.remaining() == 0 && budget.charge(0).is_ok());
        assert!(budget.charge(usize::MAX).is_err());
    }

    // Folders -----------------------------------------------------------------

    #[test]
    fn a_folder_limit_still_lists_every_folder_within_it() {
        for wide in BOTH {
            let mut writer = Writer::new(wide);
            for name in ["A", "B", "C", "D", "E"] {
                let folder = writer.folder(name, &[TOP_FOLDER]);
                writer.mail(folder, vec![(CLASS, text("IPM.Note"))], &mail(Vec::new()));
            }
            let file = writer.write("wide.pst");
            let names = |found: &Inspection| found.folders.iter().map(|folder| folder.path.join("/")).collect::<Vec<_>>();
            let found = inspect(&file, 4, 100).unwrap();
            assert_eq!(names(&found), ["", "A", "B", "C"]);
            assert!(found.truncated && found.items.len() == 3 && found.unreadable_folders == 0);
            let found = inspect(&file, 6, 100).unwrap();
            assert!(!found.truncated && found.folders.len() == 6 && found.items.len() == 5);
            let found = inspect(&file, 1, 100).unwrap();
            assert!(found.truncated && found.folders.len() == 1);
            let found = inspect(&file, 0, 100).unwrap();
            assert!(found.truncated && found.folders.is_empty());
            // A limit on items ends the listing.
            let found = inspect(&file, 100, 2).unwrap();
            assert!(found.truncated && found.items.len() == 2);
        }
    }

    #[test]
    fn a_depth_limit_leaves_out_only_what_is_deeper() {
        let mut writer = Writer::new(true);
        let mut parent = TOP_FOLDER;
        for _ in 0..MAX_FOLDER_DEPTH + 2 {
            parent = writer.folder("x", &[parent]);
        }
        writer.folder("Beside", &[TOP_FOLDER]);
        let found = inspect(&writer.write("deep.pst"), 1000, 100).unwrap();
        assert!(found.truncated && found.folders.len() == MAX_FOLDER_DEPTH + 2);
        assert_eq!(found.folders.last().unwrap().path, ["Beside"]);
    }

    #[test]
    fn folders_in_a_cycle_are_listed_once() {
        for wide in BOTH {
            let mut writer = Writer::new(wide);
            let first = writer.folder("A", &[TOP_FOLDER]);
            let second = writer.folder("B", &[first]);
            for (folder, child) in [(second, first), (second, second), (second, TOP_FOLDER), (TOP_FOLDER, second)] {
                writer.folders.get_mut(&folder).unwrap().1.push(child);
            }
            let found = inspect(&writer.write("cycle.pst"), 100, 100).unwrap();
            assert_eq!(found.folders.iter().filter(|folder| folder.node_id == first).count(), 1);
            assert!(found.folders.len() == 3 && !found.truncated);
        }
    }

    #[test]
    fn folders_name_the_folder_that_holds_them() {
        let mut writer = Writer::new(true);
        let (first, second) = (writer.folder("A", &[TOP_FOLDER]), writer.folder("A", &[TOP_FOLDER]));
        let (x, y) = (writer.folder("x", &[first]), writer.folder("y", &[second]));
        let found = inspect(&writer.write("same.pst"), 100, 100).unwrap();
        let parents: Vec<_> = found.folders.iter().map(|folder| (folder.node_id, folder.parent)).collect();
        assert_eq!(parents, [
            (TOP_FOLDER, None), (first, Some(TOP_FOLDER)), (x, Some(first)), (second, Some(TOP_FOLDER)), (y, Some(second)),
        ]);
    }

    #[test]
    fn a_listed_class_does_not_depend_on_other_columns() {
        let broken = || Value::Raw(0x1F, 0xFF_FFE0);
        for wide in BOTH {
            let mut writer = Writer::new(wide);
            for row in [
                vec![(CLASS, text("IPM.Contact")), (0x0037, broken()), (0x0E08, Value::Int(5))],
                vec![(CLASS, broken()), (0x0037, text("Kept"))],
                vec![(0x0037, text("No class"))],
                vec![(CLASS, text(""))],
                vec![(CLASS, text(&"x".repeat(MAX_LISTED_BYTES)))],
                vec![(CLASS, text(&"y".repeat(2000)))],
            ] {
                writer.mail(TOP_FOLDER, row, &mail(Vec::new()));
            }
            let found = inspect(&writer.write("classes.pst"), 100, 100).unwrap();
            let classes: Vec<_> = found.items.iter().map(|item| item.message_class.as_deref()).collect();
            let long = "y".repeat(MAX_NAME_CHARS);
            assert_eq!(classes, [Some("IPM.Contact"), None, Some(""), Some(""), None, Some(&*long)]);
            assert_eq!((found.items[0].size, found.items[1].subject.as_str()), (5, "Kept"));
            assert_eq!(found.unreadable_folders, 1);
        }
    }

    // Messages ----------------------------------------------------------------

    #[test]
    fn a_message_of_either_format() {
        for wide in BOTH {
            let long = "Long text. ".repeat(4000);
            let inner = Mail { fields: vec![(0x0037, text("Inner"))], ..mail(vec![attached(1, 1, vec![data(3)])]) };
            let mut message = mail(vec![
                attached(1, 1, vec![data(20_000), (NAME, text("own.bin")), (0x3708, text("C:\\secret"))]),
                Attached { message: Some(inner), ..attached(5, 5, Vec::new()) },
                attached(1, 1, vec![data(0)]),
            ]);
            message.fields.extend([(0x1000, text(&long)), (0x0C1A, Value::Ansi(b"J\xf6rg\0x".to_vec()))]);
            message.recipients = vec![vec![(0x0C15, Value::Int(1)), (0x3001, text("Bob"))]];
            let found = read(wide, &message, LIMITS).unwrap();
            assert!(!found.unreadable_parts && !found.budget_exceeded && !found.embedded_limit_exceeded);
            assert_eq!(value("message_class", &found.fields).unwrap(), "IPM.Note");
            assert_eq!(value("text_body", &found.fields).unwrap(), long);
            assert_eq!(find(&found.fields, "sender_name"), Some(&Field::Text(Text::Bytes(b"J\xf6rg".to_vec()))));
            assert_eq!(value("name", &found.recipients[0]).unwrap(), "Bob");
            let [file, attached, empty] = &found.attachments[..] else { panic!() };
            assert_eq!(value("long_filename", &file.fields).unwrap(), "own.bin");
            assert!(file.data.as_ref().unwrap().iter().enumerate().all(|(at, byte)| at as u8 == *byte));
            assert_eq!(file.data.as_ref().unwrap().len(), 20_000);
            assert!(!format!("{found:?}").contains("secret"));
            let inner = attached.embedded.as_ref().unwrap();
            assert_eq!(value("subject", &inner.fields).unwrap(), "Inner");
            assert_eq!(inner.attachments[0].data.as_deref(), Some(&[0, 1, 2][..]));
            assert_eq!(empty.data.as_deref(), Some(&[][..]));
        }
    }

    #[test]
    fn nothing_is_loaded_when_row_and_attachment_disagree() {
        let inner = Mail { fields: vec![(0x0037, text("canary"))], ..Default::default() };
        for wide in BOTH {
            for (row, own) in [(1, 6), (6, 1), (5, 6), (1, 5), (5, 1), (6, 5), (1, 2), (2, 1), (7, 1), (0, 1)] {
                // Loading the contents would be over the limit, and so be seen.
                let mut file = attached(row, own, vec![(0x3001, text("own name"))]);
                if own == 5 {
                    file.message = Some(inner.clone());
                } else {
                    file.own.push(data(60_000));
                }
                let found = read(wide, &mail(vec![file]), Limits { max_bytes: 20_000, ..LIMITS }).unwrap();
                assert!(found.unreadable_parts && !found.budget_exceeded, "{row} {own}");
                let [file] = &found.attachments[..] else { panic!() };
                assert!(file.data.is_none() && file.embedded.is_none() && file.method == 0);
                assert_eq!(value("long_filename", &file.fields).unwrap(), "a.bin");
            }
        }
    }

    #[test]
    fn an_attachment_without_a_method_is_not_loaded() {
        let mut file = attached(1, 1, vec![data(5)]);
        file.own.pop();
        let found = read(true, &mail(vec![file]), LIMITS).unwrap();
        assert!(found.unreadable_parts && found.attachments[0].data.is_none());
        // The attachment itself is enough when its row says nothing.
        let mut file = attached(1, 1, vec![data(5)]);
        file.row.remove(0);
        let found = read(true, &mail(vec![file]), LIMITS).unwrap();
        assert!(!found.unreadable_parts && found.attachments[0].data.is_some());
    }

    #[test]
    fn objects_and_links_are_listed_by_a_name_from_either_place() {
        for wide in BOTH {
            for method in [2, 3, 4, 6, 7] {
                let own = vec![
                    data(60_000), (NAME, text("Sheet.xls")), (0x3001, text("Sheet")), (0x3708, text("C:\\secret")),
                    (0x370D, text("\\\\server\\secret")), (0x370E, text("type/secret")),
                ];
                let mut file = attached(method, method, own);
                file.row.pop();
                file.row.push((0x3001, text("From the row")));
                let found = read(wide, &mail(vec![file]), Limits { max_bytes: 20_000, ..LIMITS }).unwrap();
                assert!(!found.unreadable_parts && !found.budget_exceeded);
                let [file] = &found.attachments[..] else { panic!() };
                assert!(file.method == i64::from(method) && file.data.is_none());
                assert_eq!(value("long_filename", &file.fields).unwrap(), "Sheet.xls");
                assert_eq!(value("display_name", &file.fields).unwrap(), "From the row");
                assert!(!format!("{found:?}").contains("secret"));
            }
        }
    }

    #[test]
    fn declared_sizes_do_not_matter_for_what_is_loaded() {
        let limits = Limits { max_bytes: 20_000, ..LIMITS };
        for wide in BOTH {
            // Without a size, and with sizes that are too small.
            for size in [None, Some(0), Some(1), Some(19_000)] {
                let declared = size.map(|size| (ATTACH_SIZE, Value::Int(size)));
                for (bytes, fits) in [(10_000, true), (60_000, false)] {
                    let mut file = attached(1, 1, vec![data(bytes)]);
                    file.own.extend(declared.clone());
                    file.row.extend(declared.clone());
                    let found = read(wide, &mail(vec![file]), limits).unwrap();
                    assert_eq!(found.attachments[0].data.as_ref().map(Vec::len), fits.then_some(bytes), "{size:?}");
                    assert!(found.budget_exceeded != fits && !found.unreadable_parts);
                }
            }
            // A size that is too large is believed.
            let file = attached(1, 1, vec![data(10), (ATTACH_SIZE, Value::Int(20_001))]);
            let found = read(wide, &mail(vec![file]), limits).unwrap();
            assert!(found.budget_exceeded && found.attachments[0].data.is_none());
        }
    }

    #[test]
    fn negative_sizes_are_refused() {
        let size = || (ATTACH_SIZE, Value::Int(-1));
        for in_row in BOTH {
            let mut file = attached(1, 1, vec![data(5)]);
            if in_row { file.row.push(size()) } else { file.own.push(size()) }
            let mut embedded = Attached { message: Some(mail(Vec::new())), ..attached(5, 5, Vec::new()) };
            if in_row { embedded.row.push(size()) } else { embedded.own.push(size()) }
            let found = read(true, &mail(vec![file, embedded]), LIMITS).unwrap();
            assert!(found.unreadable_parts && !found.budget_exceeded);
            assert!(found.attachments.len() == 1 && found.attachments[0].data.is_none());
        }
    }

    #[test]
    fn attachments_share_one_budget() {
        let limits = Limits { max_bytes: 50_000, ..LIMITS };
        let files = (0..5).map(|_| attached(1, 1, vec![data(20_000)])).collect();
        let found = read(true, &mail(files), limits).unwrap();
        let loaded = found.attachments.iter().filter(|file| file.data.is_some()).count();
        assert!(found.budget_exceeded && loaded == 2 && found.attachments.len() == 5);
        // Also through an attached message.
        let inner = mail(vec![attached(1, 1, vec![data(20_000)])]);
        let files = vec![
            attached(1, 1, vec![data(20_000)]), Attached { message: Some(inner), ..attached(5, 5, Vec::new()) },
            attached(1, 1, vec![data(20_000)]),
        ];
        let found = read(true, &mail(files), limits).unwrap();
        assert!(found.attachments[0].data.is_some() && found.attachments[2].data.is_none());
        assert!(found.attachments[1].embedded.as_ref().unwrap().attachments[0].data.is_some());
    }

    #[test]
    fn few_blocks_that_stand_for_many_bytes_are_refused() {
        for wide in BOTH {
            for levels in [1, 2] {
                // Each block is there once and is named again and again: up to 8 GB.
                let mut writer = Writer::new(wide);
                let mut tree = writer.block(&[7; 8176], false);
                for level in 1..=levels {
                    tree = writer.tree(level, &[tree; 1000], 1);
                }
                let value = Value::Tree(0x102, tree);
                let file = attached(1, 1, vec![(ATTACH_DATA, value.clone())]);
                let node = writer.mail(TOP_FOLDER, Vec::new(), &mail(vec![file]));
                let html = Mail { fields: vec![(0x1013, value)], ..Default::default() };
                let html = writer.mail(TOP_FOLDER, Vec::new(), &html);
                let name = Value::Tree(0x1F, tree);
                let people = Mail { recipients: vec![vec![(0x3001, name)]], ..Default::default() };
                let people = writer.mail(TOP_FOLDER, Vec::new(), &people);
                let archive = writer.write("many.pst");
                let found = extract(&archive, node, LIMITS).unwrap();
                assert!(found.budget_exceeded && found.attachments[0].data.is_none());
                assert_eq!(extract(&archive, html, LIMITS).unwrap_err(), PstError::BudgetExceeded);
                let found = extract(&archive, people, LIMITS).unwrap();
                assert!(found.budget_exceeded && found.recipients.is_empty());
            }
        }
    }

    #[test]
    fn a_message_with_too_many_properties_is_refused() {
        let message = Mail { fields: vec![(0x1000, text(&"x".repeat(30_000)))], ..Default::default() };
        assert_eq!(read(true, &message, Limits { max_bytes: 50_000, ..LIMITS }).unwrap_err(), PstError::BudgetExceeded);
        assert!(read(true, &message, Limits { max_bytes: 70_000, ..LIMITS }).is_ok());
    }

    #[test]
    fn attached_messages_have_limits() {
        let mut message = mail(Vec::new());
        for _ in 0..5 {
            message = mail(vec![Attached { message: Some(message), ..attached(5, 5, Vec::new()) }]);
        }
        let found = read(true, &message, LIMITS).unwrap();
        let (mut depth, mut inner) = (0, &found);
        while let Some(next) = inner.attachments.first().and_then(|file| file.embedded.as_ref()) {
            (depth, inner) = (depth + 1, next);
        }
        assert!(depth == LIMITS.max_depth && inner.embedded_limit_exceeded);
    }

    #[test]
    fn store_properties_do_not_bypass_extraction_budget() {
        // P-R2-1: oversized store property on NID_MESSAGE_STORE (0x21) is never loaded by extract().
        let mut writer = Writer::new(true);
        writer.store_fields.push((0x3004, Value::Data(vec![b's'; 200_000])));
        let node = writer.mail(TOP_FOLDER, Vec::new(), &mail(Vec::new()));
        let archive = writer.write("big-store.pst");
        let found = extract(&archive, node, Limits { max_bytes: 4_000, ..LIMITS }).unwrap();
        assert_eq!(value("subject", &found.fields).as_deref(), Some("Hi"));
    }

    #[test]
    fn table_heap_column_is_charged_before_decoding() {
        // P-R2-1: heap-backed recipient table string is charged against the remaining budget before decoding.
        let long_name = "R".repeat(400);
        let msg = Mail {
            fields: vec![(CLASS, text("IPM.Note")), (0x0037, text("Hi"))],
            recipients: vec![vec![(0x3001, text(&long_name)), (0x39FE, text(&long_name))]],
            files: Vec::new(),
        };
        let mut writer = Writer::new(true);
        let node = writer.mail(TOP_FOLDER, Vec::new(), &msg);
        let archive = writer.write("heap-col.pst");
        let ok = extract(&archive, node, LIMITS).unwrap();
        assert!(!ok.budget_exceeded && ok.recipients.len() == 1);
        let mut saw_budget = false;
        for cap in (500..4_000).step_by(50) {
            if let Ok(found) = extract(&archive, node, Limits { max_bytes: cap, ..LIMITS }) {
                if found.budget_exceeded && found.recipients.is_empty() {
                    saw_budget = true;
                    break;
                }
            }
        }
        assert!(saw_budget);
    }

    #[test]
    fn duplicate_attachment_methods_are_refused() {
        // P-R2-2: duplicate PidTagAttachMethod records (6 then 1) fail property-context parsing.
        let mut file = Attached {
            row: vec![(ATTACH_METHOD, Value::Int(1)), (NAME, text("trap.bin"))],
            own: vec![
                (ATTACH_METHOD, Value::Int(6)),
                (ATTACH_METHOD, Value::Int(1)),
                data(16),
            ],
            message: None,
            keep_duplicates: true,
        };
        let found = read(true, &mail(vec![file.clone()]), LIMITS).unwrap();
        assert!(found.unreadable_parts && found.attachments[0].data.is_none());
        file.own = vec![(ATTACH_METHOD, Value::Int(6)), (ATTACH_METHOD, Value::Int(5))];
        file.row = vec![(ATTACH_METHOD, Value::Int(5)), (NAME, text("msg.msg"))];
        file.message = Some(mail(Vec::new()));
        let found = read(true, &mail(vec![file]), LIMITS).unwrap();
        assert!(found.unreadable_parts && found.attachments[0].embedded.is_none());
    }

    #[test]
    fn malformed_message_class_is_unreadable() {
        // P-R2-8: present non-text PidTagMessageClass is unreadable in both listing and extraction.
        let mut writer = Writer::new(true);
        let node = writer.mail(
            TOP_FOLDER,
            vec![(CLASS, Value::Int(7)), (0x0037, text("Bad"))],
            &Mail { fields: vec![(CLASS, Value::Int(7)), (0x0037, text("Bad"))], ..Default::default() },
        );
        let archive = writer.write("bad-class.pst");
        let listed = inspect(&archive, 10, 10).unwrap();
        assert_eq!(listed.unreadable_folders, 1);
        assert_eq!(listed.items.len(), 1);
        assert_eq!(listed.items[0].message_class, None);
        assert_eq!(extract(&archive, node, LIMITS).unwrap_err(), PstError::Unreadable);
    }
}
