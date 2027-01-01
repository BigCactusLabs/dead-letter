//! Read-only Outlook `.pst` reader for dead-letter, on Microsoft's `outlook-pst`.
//!
//! The archive is untrusted. It is opened for reading only, every list has a
//! limit, and nothing that an attachment merely points to is ever followed.
//! Malformed input can still panic or exhaust memory in the upstream parser, so
//! `dead_letter` loads this module only inside a disposable worker process.
//!
//! [`inspect`] and [`extract`] are plain Rust. The Python functions wrap them
//! and exist only with the `pyo3` feature.

use std::{
    collections::HashSet,
    fmt,
    fs::File,
    io::{self, Read},
    marker::PhantomData,
    path::{Path, PathBuf},
    rc::Rc,
};

use outlook_pst::{
    ltp::{
        prop_context::PropertyValue,
        table_context::{TableContext, TableRowData},
    },
    messaging::{
        attachment::{AnsiAttachment, Attachment as PstAttachment, AttachmentData, UnicodeAttachment},
        folder::Folder as PstFolder,
        message::{AnsiMessage, Message as PstMessage, UnicodeMessage},
        store::{AnsiStore, EntryId, Store, UnicodeStore},
    },
    ndb::{
        block_id::{AnsiBlockId, UnicodeBlockId},
        node_id::{NodeId, NodeIdType},
    },
    AnsiPstFile, PstFile, PstReader, UnicodePstFile,
};

#[cfg(feature = "pyo3")]
mod python;
mod raw;

use raw::{Archive, Node};

/// Folders nested deeper than this are not listed.
const MAX_FOLDER_DEPTH: usize = 64;
const MAX_NAME_CHARS: usize = 512;
const HEADER_BYTES: usize = 514;

const ATTACH_BY_VALUE: i64 = 1;
const ATTACH_EMBEDDED_MESSAGE: i64 = 5;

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
    let version = header
        .get(10..12)
        .map(|raw| u16::from_le_bytes([raw[0], raw[1]]))
        .ok_or(PstError::InvalidFormat)?;
    if client == b"SO" || matches!(version, 21 | 36) {
        return Err(PstError::Ost);
    }
    if client != b"SM" {
        return Err(PstError::InvalidFormat);
    }
    let (format, crypt_offset) = match version {
        14 | 15 => (Format::Ansi, 461),
        23 => (Format::Unicode, 513),
        _ => return Err(PstError::InvalidFormat),
    };
    match header.get(crypt_offset) {
        Some(0..=2) => Ok(format),
        Some(0x10) => Err(PstError::Ost),
        _ => Err(PstError::InvalidFormat),
    }
}

/// Text as stored: a string of an ANSI property stays in its unknown code page.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Text {
    Unicode(String),
    Bytes(Vec<u8>),
}

impl Text {
    fn len(&self) -> usize {
        match self {
            Self::Unicode(text) => text.len(),
            Self::Bytes(bytes) => bytes.len(),
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Field {
    Text(Text),
    Int(i64),
    Bool(bool),
    Binary(Vec<u8>),
}

impl Field {
    fn len(&self) -> usize {
        match self {
            Self::Text(text) => text.len(),
            Self::Binary(bytes) => bytes.len(),
            Self::Int(_) | Self::Bool(_) => 0,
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
    (0x001A, "message_class"),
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

/// Without the path of a linked file (0x3708, 0x370D): it is never read out.
const ATTACHMENT_FIELDS: &[(u16, &str)] = &[
    (0x3707, "long_filename"),
    (0x3704, "short_filename"),
    (0x3001, "display_name"),
    (0x3703, "extension"),
    (0x370E, "mime_tag"),
    (0x3712, "content_id"),
    (0x7FFE, "hidden"),
    (0x0E20, "size"),
];

/// Cumulative limits for one message and everything embedded in it.
#[derive(Clone, Copy, Debug)]
pub struct Limits {
    pub max_bytes: usize,
    pub max_parts: usize,
    pub max_depth: usize,
    pub max_embedded: usize,
}

struct Budget {
    limits: Limits,
    bytes: usize,
    parts: usize,
    embedded: usize,
}

impl Budget {
    fn charge(&mut self, count: usize) -> Result<(), PstError> {
        let total = self.bytes.saturating_add(count);
        if total > self.limits.max_bytes {
            return Err(PstError::BudgetExceeded);
        }
        self.bytes = total;
        Ok(())
    }

    fn charge_fields(&mut self, fields: &Fields) -> Result<(), PstError> {
        let size = fields.iter().fold(0_usize, |sum, (_, field)| sum.saturating_add(field.len()));
        self.charge(size)
    }

    fn take_part(&mut self) -> bool {
        let allowed = self.parts < self.limits.max_parts;
        self.parts += usize::from(allowed);
        allowed
    }

    fn has_room_for(&self, declared: i64) -> bool {
        usize::try_from(declared)
            .is_ok_and(|size| size <= self.limits.max_bytes.saturating_sub(self.bytes))
    }
}

#[derive(Debug, Default)]
pub struct Attachment {
    /// `PidTagAttachMethod`; 0 when the row does not say, and then nothing is read.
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

/// What differs between the Unicode and the ANSI types of `outlook-pst`.
trait Flavor {
    type Store: Store;
    type Message: PstMessage + 'static;
    const WIDE: bool;

    fn open(reader: Box<dyn PstReader>) -> io::Result<Rc<Self::Store>>;
    fn read_message(
        store: Rc<Self::Store>,
        entry: &EntryId,
        properties: &[u16],
    ) -> io::Result<Rc<Self::Message>>;
    fn read_attachment(
        message: &Rc<Self::Message>,
        node: NodeId,
    ) -> io::Result<Rc<dyn PstAttachment>>;
    /// The decoded data of a block.
    fn read_block(reader: Box<dyn PstReader>, block: u64) -> io::Result<Vec<u8>>;
}

macro_rules! flavor {
    ($name:ident, $wide:literal, $file:ty, $store:ty, $message:ty, $attachment:ty, $id:ty, $integer:ty) => {
        struct $name;

        impl Flavor for $name {
            type Store = $store;
            type Message = $message;
            const WIDE: bool = $wide;

            fn open(reader: Box<dyn PstReader>) -> io::Result<Rc<Self::Store>> {
                <$store>::read(Rc::new(<$file>::read_from(reader)?))
            }

            fn read_message(
                store: Rc<Self::Store>,
                entry: &EntryId,
                properties: &[u16],
            ) -> io::Result<Rc<Self::Message>> {
                <$message>::read(store, entry, Some(properties))
            }

            fn read_attachment(
                message: &Rc<Self::Message>,
                node: NodeId,
            ) -> io::Result<Rc<dyn PstAttachment>> {
                Ok(<$attachment>::read(message.clone(), node, None)?)
            }

            fn read_block(reader: Box<dyn PstReader>, block: u64) -> io::Result<Vec<u8>> {
                let block = <$integer>::try_from(block)
                    .map_err(|_| io::Error::from(io::ErrorKind::InvalidData))?;
                <$file>::read_from(reader)?.read_block(<$id>::from(block))
            }
        }
    };
}

flavor!(UnicodeFlavor, true, UnicodePstFile, UnicodeStore, UnicodeMessage, UnicodeAttachment, UnicodeBlockId, u64);
flavor!(AnsiFlavor, false, AnsiPstFile, AnsiStore, AnsiMessage, AnsiAttachment, AnsiBlockId, u32);

/// Check the archive at `path`, which is never opened for writing.
///
/// `UnicodePstFile::open` would also take a write handle, so files are opened
/// here and only handed over as readers.
fn open_format(path: &Path) -> Result<Format, PstError> {
    let mut header = Vec::with_capacity(HEADER_BYTES);
    let file = File::open(path)?;
    if !file.metadata()?.is_file() {
        return Err(PstError::InvalidFormat);
    }
    file.take(HEADER_BYTES as u64).read_to_end(&mut header)?;
    check_header(&header)
}

// --- Listing -----------------------------------------------------------------

#[derive(Debug)]
pub struct Folder {
    pub node_id: u32,
    /// Display names from the top of the mail folders; empty for that folder itself.
    pub path: Vec<String>,
    pub content_count: i64,
}

#[derive(Debug)]
pub struct Item {
    pub node_id: u32,
    /// Index in `Inspection::folders`.
    pub folder: usize,
    pub message_class: String,
    pub subject: String,
    pub size: i64,
}

#[derive(Debug)]
pub struct Inspection {
    pub format: Format,
    pub store_name: String,
    pub folders: Vec<Folder>,
    pub items: Vec<Item>,
    /// A limit ended the listing, so there is more in the archive.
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

/// The values of `wanted` in one table row, in that order.
fn row_fields(
    table: &dyn TableContext,
    row: &TableRowData,
    wanted: &[(u16, &'static str)],
) -> io::Result<Fields> {
    let context = table.context();
    let values = row.columns(context)?;
    let mut fields = Fields::new();
    for (id, name) in wanted {
        let Some((column, Some(value))) =
            context.columns().iter().zip(&values).find(|(column, _)| column.prop_id() == *id)
        else {
            continue;
        };
        if let Some(found) = field(&table.read_column(value, column.prop_type())?) {
            fields.push((name, found));
        }
    }
    Ok(fields)
}

fn take_int(fields: &Fields, name: &str) -> Option<i64> {
    fields.iter().find_map(|(key, value)| match value {
        Field::Int(value) if *key == name => Some(*value),
        _ => None,
    })
}

fn take_text(fields: &Fields, name: &str) -> Option<Text> {
    fields.iter().find_map(|(key, value)| match value {
        Field::Text(text) if *key == name => Some(text.clone()),
        _ => None,
    })
}

/// List the folders and items below the top of the mail folders, without opening any item.
pub fn inspect(path: &Path, max_folders: usize, max_items: usize) -> Result<Inspection, PstError> {
    let format = open_format(path)?;
    let reader = Box::new(File::open(path)?);
    let store: Rc<dyn Store> = match format {
        Format::Unicode => UnicodeFlavor::open(reader)?,
        Format::Ansi => AnsiFlavor::open(reader)?,
    };
    let properties = store.properties();
    let top = properties.ipm_sub_tree_entry_id()?;
    let mut found = Inspection {
        format,
        store_name: properties.display_name().unwrap_or_default().chars().take(MAX_NAME_CHARS).collect(),
        folders: Vec::new(),
        items: Vec::new(),
        truncated: false,
        unreadable_folders: 0,
    };
    let mut seen_folders = HashSet::from([u32::from(top.node_id())]);
    let mut seen_items = HashSet::new();
    // Depth first, in the order of the folder tables.
    let mut pending = vec![(top, None::<Vec<String>>)];
    while let Some((entry, parent)) = pending.pop() {
        if found.folders.len() >= max_folders {
            found.truncated = true;
            break;
        }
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
        let path = match parent {
            None => Vec::new(),
            Some(mut path) => {
                path.push(
                    folder.properties().display_name().unwrap_or_default().chars()
                        .filter(|c| *c != '\0').take(MAX_NAME_CHARS).collect(),
                );
                path
            }
        };
        let content_count = i64::from(folder.properties().content_count().unwrap_or(0));
        let index = found.folders.len();
        found.folders.push(Folder { node_id, path: path.clone(), content_count });
        let listed_all = list_items(folder.as_ref(), index, max_items, &mut seen_items, &mut found);
        // A table that cannot be read is absent here, unlike an empty one.
        if !listed_all || (folder.contents_table().is_none() && content_count > 0) {
            found.unreadable_folders += 1;
        }
        if found.truncated {
            break;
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
            // Search folders only repeat items of the other ones.
            if !matches!(child.id_type(), Ok(NodeIdType::NormalFolder)) {
                continue;
            }
            // Each folder is visited once, whatever cycle the tables describe.
            if !seen_folders.insert(u32::from(child)) {
                continue;
            }
            if path.len() >= MAX_FOLDER_DEPTH || seen_folders.len() > max_folders.saturating_add(1) {
                found.truncated = true;
                break;
            }
            children.push((properties.make_entry_id(child)?, Some(path.clone())));
        }
        pending.extend(children.into_iter().rev());
    }
    Ok(found)
}

/// Add the items of one folder; false when a row cannot be read.
fn list_items(
    folder: &dyn PstFolder,
    index: usize,
    max_items: usize,
    seen: &mut HashSet<u32>,
    found: &mut Inspection,
) -> bool {
    const COLUMNS: &[(u16, &str)] = &[(0x001A, "class"), (0x0037, "subject"), (0x0E08, "size")];
    let Some(table) = folder.contents_table() else {
        return true;
    };
    let mut complete = true;
    for row in table.rows_matrix() {
        let node = NodeId::from(u32::from(row.id()));
        if !matches!(node.id_type(), Ok(NodeIdType::NormalMessage)) || !seen.insert(u32::from(node)) {
            continue;
        }
        if found.items.len() >= max_items {
            found.truncated = true;
            break;
        }
        // The item itself can still be read when its row cannot.
        let fields = row_fields(table.as_ref(), row, COLUMNS).unwrap_or_else(|_| {
            complete = false;
            Fields::new()
        });
        found.items.push(Item {
            node_id: u32::from(node),
            folder: index,
            message_class: take_text(&fields, "class").map(listed_text).unwrap_or_default(),
            subject: take_text(&fields, "subject").map(listed_subject).unwrap_or_default(),
            size: take_int(&fields, "size").unwrap_or(0),
        });
    }
    complete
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
    path: PathBuf,
    archive: Archive,
    item: NodeId,
    budget: Budget,
    flavor: PhantomData<F>,
}

impl<F: Flavor> Extraction<F> {
    fn run(path: &Path, item: NodeId, limits: Limits) -> Result<Message, PstError> {
        let archive = Archive::new(path, F::WIDE)?;
        let node = archive.node(u32::from(item))?;
        let budget = Budget { limits, bytes: 0, parts: 0, embedded: 0 };
        let mut extraction =
            Self { path: path.to_owned(), archive, item, budget, flavor: PhantomData };
        extraction.message(Box::new(File::open(path)?), node, 0)
    }

    /// Read the message that stands in the place of the item in `reader`; `node` is its node.
    fn message(
        &mut self,
        reader: Box<dyn PstReader>,
        node: Node,
        depth: usize,
    ) -> Result<Message, PstError> {
        let store = F::open(reader)?;
        let entry = store.properties().make_entry_id(self.item)?;
        let ids: Vec<u16> = MESSAGE_FIELDS.iter().map(|(id, _)| *id).collect();
        let message = F::read_message(store, &entry, &ids)?;
        let properties = message.properties();
        let mut found = Message {
            fields: MESSAGE_FIELDS
                .iter()
                .filter_map(|(id, name)| Some((*name, field(properties.get(*id)?)?)))
                .collect(),
            ..Default::default()
        };
        self.budget.charge_fields(&found.fields)?;

        if let Some(table) = message.attachment_table() {
            for row in table.rows_matrix() {
                if !self.budget.take_part() {
                    found.budget_exceeded = true;
                    break;
                }
                match self.attachment(&message, node, table.as_ref(), row, depth, &mut found) {
                    Ok(Some(attachment)) => found.attachments.push(attachment),
                    Ok(None) => {}
                    Err(PstError::BudgetExceeded) => found.budget_exceeded = true,
                    Err(_) => found.unreadable_parts = true,
                }
            }
        }

        // Last, because the names of the recipients are also in the message itself.
        if let Some(table) = message.recipient_table() {
            for row in table.rows_matrix() {
                let fields = match row_fields(table.as_ref(), row, RECIPIENT_FIELDS) {
                    Ok(fields) => fields,
                    Err(_) => {
                        found.unreadable_parts = true;
                        continue;
                    }
                };
                if !self.budget.take_part() || self.budget.charge_fields(&fields).is_err() {
                    // Part of a list would pass for all of it.
                    found.recipients.clear();
                    found.budget_exceeded = true;
                    break;
                }
                found.recipients.push(fields);
            }
        }
        Ok(found)
    }

    /// Read one attachment; `Ok(None)` when a limit on attached messages leaves it out.
    fn attachment(
        &mut self,
        message: &Rc<F::Message>,
        node: Node,
        table: &dyn TableContext,
        row: &TableRowData,
        depth: usize,
        found: &mut Message,
    ) -> Result<Option<Attachment>, PstError> {
        // The row says how the attachment is stored before any of it is read.
        let method =
            take_int(&row_fields(table, row, &[(0x3705, "method")])?, "method").unwrap_or(0);
        let fields = row_fields(table, row, ATTACHMENT_FIELDS)?;
        let id = u32::from(row.id());
        let mut result = Attachment { method, fields, ..Default::default() };
        match method {
            ATTACH_EMBEDDED_MESSAGE => {
                let limits = self.budget.limits;
                if depth >= limits.max_depth || self.budget.embedded >= limits.max_embedded {
                    found.embedded_limit_exceeded = true;
                    return Ok(None);
                }
                self.budget.embedded += 1;
                self.budget.charge_fields(&result.fields)?;
                let inner = self.attached_node(node, id)?;
                let view = self.archive.view(u32::from(self.item), inner)?;
                result.embedded = Some(Box::new(self.message(Box::new(view), inner, depth + 1)?));
                return Ok(Some(result));
            }
            ATTACH_BY_VALUE => {
                // Refused by its declared size, before the bytes are in memory.
                if self.budget.has_room_for(take_int(&result.fields, "size").unwrap_or(0).max(0)) {
                    match Self::file_contents(message, id, &mut result.fields) {
                        Ok(data) => result.data = Some(data),
                        Err(_) => found.unreadable_parts = true,
                    }
                } else {
                    found.budget_exceeded = true;
                }
            }
            // Linked files and OLE objects are only listed: no path of a link is
            // read out, and no byte of an object is loaded.
            _ => {}
        }
        self.budget.charge_fields(&result.fields)?;
        if result.data.as_ref().is_some_and(|data| self.budget.charge(data.len()).is_err()) {
            result.data = None;
            found.budget_exceeded = true;
        }
        Ok(Some(result))
    }

    /// The bytes of a file stored in the message, and `fields` from the attachment itself.
    fn file_contents(
        message: &Rc<F::Message>,
        id: u32,
        fields: &mut Fields,
    ) -> Result<Vec<u8>, PstError> {
        let attachment = F::read_attachment(message, NodeId::from(id))?;
        let properties = attachment.properties();
        // A row that disagrees with its attachment is not believed.
        if properties.attachment_method().map(i64::from).ok() != Some(ATTACH_BY_VALUE) {
            return Err(PstError::Unreadable);
        }
        *fields = ATTACHMENT_FIELDS
            .iter()
            .filter_map(|(id, name)| Some((*name, field(properties.get(*id)?)?)))
            .collect();
        match attachment.data() {
            Some(AttachmentData::Binary(value)) => Ok(value.buffer().to_vec()),
            _ => Err(PstError::Unreadable),
        }
    }

    /// The node of the message that the attachment `id` of the message `outer` holds.
    fn attached_node(&self, outer: Node, id: u32) -> Result<Node, PstError> {
        let attachment = self.archive.subnode(outer.subnodes, id)?.ok_or(PstError::Unreadable)?;
        let data = F::read_block(Box::new(File::open(&self.path)?), attachment.data)?;
        let inner = raw::attached_message(&data)?;
        // Among the subnodes of the attachment, or where `outlook-pst` expects it.
        for tree in [attachment.subnodes, outer.subnodes] {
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
    use std::path::PathBuf;

    const LIMITS: Limits =
        Limits { max_bytes: 1 << 20, max_parts: 64, max_depth: 3, max_embedded: 16 };

    fn header(client: &[u8; 2], version: u16, crypt: u8) -> Vec<u8> {
        let mut data = vec![0; HEADER_BYTES];
        data[..4].copy_from_slice(b"!BDN");
        data[8..10].copy_from_slice(client);
        data[10..12].copy_from_slice(&version.to_le_bytes());
        data[if version < 20 { 461 } else { 513 }] = crypt;
        data
    }

    fn empty_pst() -> PathBuf {
        Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/data/Empty.pst")
    }

    fn temporary(name: &str, data: &[u8]) -> PathBuf {
        let path = std::env::temp_dir().join(format!("dead-letter-pst-{}-{name}", std::process::id()));
        std::fs::write(&path, data).unwrap();
        path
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
            header(b"SM", 23, 1)[..513].to_vec(),
            header(b"SM", 23, 1)[..9].to_vec(),
            Vec::new(),
        ] {
            assert_eq!(check_header(&data), Err(PstError::InvalidFormat));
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
        let path = temporary("header.pst", &header(b"SM", 23, 1));
        assert_eq!(inspect(&path, 10, 10).unwrap_err(), PstError::Unreadable);
        assert_eq!(extract(&path, 0x200024, LIMITS).unwrap_err(), PstError::Unreadable);
        std::fs::remove_file(path).unwrap();
    }

    #[test]
    fn inspects_the_empty_archive_without_changing_it() {
        let before = std::fs::read(empty_pst()).unwrap();
        let found = inspect(&empty_pst(), 100, 100).unwrap();
        assert_eq!(found.format, Format::Unicode);
        assert!(!found.truncated && found.items.is_empty());
        assert_eq!(found.unreadable_folders, 0);
        assert!(found.folders[0].path.is_empty());
        assert!(found.folders.iter().skip(1).all(|folder| !folder.path.is_empty()));
        assert_eq!(std::fs::read(empty_pst()).unwrap(), before);
    }

    #[test]
    fn works_on_a_file_that_cannot_be_written() {
        let path = temporary("read-only.pst", &std::fs::read(empty_pst()).unwrap());
        let mut permissions = std::fs::metadata(&path).unwrap().permissions();
        permissions.set_readonly(true);
        std::fs::set_permissions(&path, permissions).unwrap();
        assert!(inspect(&path, 100, 100).is_ok());
        #[cfg(unix)]
        std::fs::remove_file(path).unwrap();
    }

    #[test]
    fn folder_limit_truncates() {
        let found = inspect(&empty_pst(), 1, 100).unwrap();
        assert!(found.truncated && found.folders.len() == 1);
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
        let mut budget = Budget {
            limits: Limits { max_bytes: 10, max_parts: 1, max_depth: 0, max_embedded: 0 },
            bytes: 0,
            parts: 0,
            embedded: 0,
        };
        assert!(budget.charge(6).is_ok() && budget.charge(6).is_err() && budget.charge(4).is_ok());
        assert!(budget.take_part() && !budget.take_part());
        assert!(budget.has_room_for(0) && !budget.has_room_for(1) && !budget.has_room_for(-1));
        assert!(budget.charge(usize::MAX).is_err());
    }
}
