//! The structures of a PST file that `outlook-pst` does not give out, or only without a limit.
//!
//! `outlook-pst` loads every property of a store, message, or attachment, whatever its
//! size and method, before a caller can look at any. So message extraction reads
//! property lists, tables, and node data directly here: the size of all data comes from
//! the block tree of the file and is charged to the [`Budget`] before any of it is loaded.
//!
//! An attached message is a subnode of its attachment ([MS-PST] 2.3.3.5 and
//! 2.4.6.2.2). [`Archive`] finds that subnode directly and extracts it through the
//! same budgeted reader.
//!
//! Every walk goes down a fixed number of levels at most, so a cycle in the file
//! always ends.

use std::{
    cell::RefCell,
    collections::{BTreeMap, HashMap},
    fs::File,
    io::{self, Read, Seek, SeekFrom},
    path::Path,
    rc::Rc,
};

use crate::{Budget, Field, PstError, Text};

type Result<T> = std::result::Result<T, PstError>;
/// Gives the decoded data of one data block, after a check of its checksum.
pub type DataBlocks = Box<dyn Fn(u64) -> io::Result<Vec<u8>>>;

const PAGE_BYTES: usize = 512;
const MAX_BLOCK_BYTES: usize = 8192;
/// Pages of the two B-trees that are kept in memory.
const MAX_PAGES: usize = 256;
/// Deeper trees are damaged: each level has at least two entries.
const MAX_LEVELS: u8 = 8;
/// A data tree has at most two levels above its data blocks.
const MAX_DATA_LEVELS: u8 = 2;
/// The keys of a property list have 16 bits.
const MAX_RECORDS: usize = 1 << 16;
/// What one table row costs in memory beside its bytes.
const ROW_OVERHEAD: usize = 128;
/// The bit of a block id that marks a block of ids, and not of data.
const INTERNAL: u64 = 2;
const DATA_TREE_BLOCK: u8 = 1;
const SUBNODE_BLOCK: u8 = 2;
const HEAP_SIGNATURE: u8 = 0xEC;
const TREE_SIGNATURE: u8 = 0xB5;
const PROPERTY_LIST: u8 = 0xBC;
const TABLE: u8 = 0x7C;
pub const ATTACH_DATA: u16 = 0x3701;

/// Property types of [MS-OXCDATA] 2.11.1.
mod kind {
    pub const INTEGER16: u16 = 0x0002;
    pub const INTEGER32: u16 = 0x0003;
    pub const BOOLEAN: u16 = 0x000B;
    pub const OBJECT: u16 = 0x000D;
    pub const INTEGER64: u16 = 0x0014;
    pub const STRING8: u16 = 0x001E;
    pub const UNICODE: u16 = 0x001F;
    pub const TIME: u16 = 0x0040;
    pub const BINARY: u16 = 0x0102;
}

/// The blocks of a node: its data and the tree of its own subnodes (0 for none).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Node {
    pub data: u64,
    pub subnodes: u64,
}

/// One file, and where its two B-trees start.
pub struct Archive {
    file: RefCell<File>,
    /// Unicode files have 8-byte ids and offsets, ANSI files 4-byte ones.
    wide: bool,
    node_tree: u64,
    block_tree: u64,
    pages: RefCell<HashMap<u64, Rc<Vec<u8>>>>,
    data_blocks: DataBlocks,
}

struct Entry {
    page: Rc<Vec<u8>>,
    /// Where the entry starts in `page`.
    start: usize,
}

/// Where a block is, and how much data it has without its trailer.
struct Extent {
    id: u64,
    at: u64,
    size: usize,
}

/// A heap ([MS-PST] 2.3.1), by its blocks.
pub struct Heap(Vec<Vec<u8>>);

struct Column {
    prop_type: u16,
    prop_id: u16,
    offset: usize,
    size: usize,
    bit: usize,
}

enum TableRows {
    Empty,
    Heap(u32),
    Blocks(Vec<Vec<u8>>),
}

/// A table context ([MS-PST] 2.3.4) read within a [`Budget`].
pub struct Table {
    heap: Heap,
    subnodes: u64,
    end_1: usize,
    row_bytes: usize,
    columns: Vec<Column>,
    rows: TableRows,
}

/// The property list of one node. Only [`Archive::property`] loads a long value.
pub struct Properties {
    node: Node,
    heap: Heap,
    /// Type and stored value by property id.
    records: BTreeMap<u16, (u16, u32)>,
}

fn damaged() -> PstError {
    PstError::Unreadable
}

/// A little-endian integer of `size` bytes at `start`.
fn integer(data: &[u8], start: usize, size: usize) -> Result<u64> {
    let bytes = data.get(start..start.saturating_add(size)).ok_or_else(damaged)?;
    Ok(bytes.iter().rev().fold(0, |value, byte| value << 8 | u64::from(*byte)))
}

fn short(data: &[u8], start: usize) -> Result<usize> {
    Ok(integer(data, start, 2)? as usize)
}

fn long(data: &[u8], start: usize) -> Result<u32> {
    Ok(integer(data, start, 4)? as u32)
}

/// The checksum of [MS-PST] 5.3.
pub fn checksum(data: &[u8]) -> u32 {
    data.iter().fold(0, |sum, byte| {
        (0..8).fold(sum ^ u32::from(*byte), |sum, _| sum >> 1 ^ (0xEDB8_8320 & (sum & 1).wrapping_neg()))
    })
}

/// The value of a property that is stored outside its record.
pub(crate) fn decode(kind: u16, mut data: Vec<u8>) -> Result<Field> {
    Ok(match kind {
        kind::STRING8 => {
            data.truncate(data.iter().position(|byte| *byte == 0).unwrap_or(data.len()));
            Field::Text(Text::Bytes(data))
        }
        kind::UNICODE => {
            let units = data.chunks_exact(2).map(|unit| u16::from_le_bytes([unit[0], unit[1]]));
            let units: Vec<u16> = units.take_while(|unit| *unit != 0).collect();
            Field::Text(Text::Unicode(String::from_utf16_lossy(&units)))
        }
        kind::BINARY => Field::Binary(data),
        _ => Field::Int(integer(&data, 0, 8)? as i64),
    })
}

/// Whether a value of this type is one that [`decode`] takes.
pub(crate) fn is_stored(kind: u16) -> bool {
    matches!(kind, kind::INTEGER64 | kind::TIME | kind::STRING8 | kind::UNICODE | kind::BINARY)
}

impl Heap {
    pub(crate) fn item(&self, id: u32) -> Result<&[u8]> {
        // Node type 0 in the low bits, then the position in the block, then the block.
        let (index, block) = ((id >> 5 & 0x7FF) as usize, self.0.get((id >> 16) as usize));
        let block = block.ok_or_else(damaged)?;
        let map = short(block, 0)?;
        if id & 0x1F != 0 || index == 0 || index > short(block, map)? {
            return Err(damaged());
        }
        let bounds = map + 2 + 2 * index;
        block.get(short(block, bounds)?..short(block, bounds + 2)?).ok_or_else(damaged)
    }

    /// The item that describes all others, if this is a heap of the type `client`.
    fn root(&self, client: u8) -> Result<&[u8]> {
        let first = self.0.first().ok_or_else(damaged)?;
        if first.get(2..4) != Some(&[HEAP_SIGNATURE, client]) {
            return Err(damaged());
        }
        self.item(long(first, 4)?)
    }

    /// The records of a property list.
    fn records(&self) -> Result<BTreeMap<u16, (u16, u32)>> {
        let tree = self.root(PROPERTY_LIST)?;
        // Type, key size, value size, index levels.
        if tree.get(..3) != Some(&[TREE_SIGNATURE, 2, 6]) || tree.get(3).is_none_or(|levels| *levels > MAX_LEVELS) {
            return Err(damaged());
        }
        let mut records = BTreeMap::new();
        let mut items = vec![long(tree, 4)?];
        if items == [0] {
            return Ok(records);
        }
        for _ in 0..tree[3] {
            let mut below = Vec::new();
            for id in items {
                for entry in self.item(id)?.chunks_exact(6) {
                    below.push(long(entry, 2)?);
                }
                if below.len() > MAX_RECORDS {
                    return Err(damaged());
                }
            }
            items = below;
        }
        let mut count = 0;
        for id in items {
            let item = self.item(id)?;
            count += item.len() / 8;
            if count > MAX_RECORDS {
                return Err(damaged());
            }
            for record in item.chunks_exact(8) {
                let id = short(record, 0)? as u16;
                if records.insert(id, (short(record, 2)? as u16, long(record, 4)?)).is_some() {
                    return Err(damaged());
                }
            }
        }
        Ok(records)
    }
}

impl Properties {
    pub fn node(&self) -> Node {
        self.node
    }

    /// Whether `id` is present with a non-text property type.
    pub fn has_non_text(&self, id: u16) -> bool {
        self.records.get(&id).is_some_and(|(prop_type, _)| !matches!(*prop_type, kind::STRING8 | kind::UNICODE))
    }

    /// The node id of the message that an attachment holds.
    pub fn attached_message(&self) -> Result<u32> {
        match self.records.get(&ATTACH_DATA) {
            Some((kind::OBJECT, value)) => long(self.heap.item(*value)?, 0),
            _ => Err(damaged()),
        }
    }

    /// Whether the property is there, as binary data of no length.
    pub fn is_empty_binary(&self, id: u16) -> bool {
        self.records.get(&id) == Some(&(kind::BINARY, 0))
    }
}

impl Archive {
    pub fn new(path: &Path, wide: bool, data_blocks: DataBlocks) -> Result<Self> {
        let mut archive = Self {
            file: RefCell::new(File::open(path)?),
            wide,
            node_tree: 0,
            block_tree: 0,
            pages: RefCell::default(),
            data_blocks,
        };
        let header = archive.read_at(0, 248)?;
        let (nodes, blocks) = if wide { (224, 240) } else { (188, 196) };
        archive.node_tree = integer(&header, nodes, archive.id_bytes())?;
        archive.block_tree = integer(&header, blocks, archive.id_bytes())?;
        Ok(archive)
    }

    fn id_bytes(&self) -> usize {
        if self.wide { 8 } else { 4 }
    }

    /// Read `size` bytes, which is never more than a block.
    fn read_at(&self, start: u64, size: usize) -> Result<Vec<u8>> {
        let mut file = self.file.borrow_mut();
        file.seek(SeekFrom::Start(start))?;
        let mut data = vec![0; size];
        file.read_exact(&mut data)?;
        Ok(data)
    }

    fn page(&self, start: u64) -> Result<Rc<Vec<u8>>> {
        if let Some(page) = self.pages.borrow().get(&start) {
            return Ok(page.clone());
        }
        let page = Rc::new(self.read_at(start, PAGE_BYTES)?);
        let mut pages = self.pages.borrow_mut();
        if pages.len() >= MAX_PAGES {
            pages.clear();
        }
        pages.insert(start, page.clone());
        Ok(page)
    }

    /// The leaf entry for `key` in the B-tree whose root page is at `root`.
    fn find(&self, root: u64, key: u64) -> Result<Entry> {
        let id = self.id_bytes();
        let (meta, mut page_at, mut above) = (if self.wide { 488 } else { 496 }, root, MAX_LEVELS);
        loop {
            let page = self.page(page_at)?;
            let (count, size, level) =
                (usize::from(page[meta]), usize::from(page[meta + 2]), page[meta + 3]);
            if size < 3 * id || count * size > meta || level >= above {
                return Err(damaged());
            }
            let mut last = None;
            for start in (0..count).map(|index| index * size) {
                if integer(&page, start, id)? > key {
                    break;
                }
                last = Some(start);
            }
            let start = last.ok_or_else(damaged)?;
            if level == 0 {
                if integer(&page, start, id)? != key {
                    return Err(damaged());
                }
                return Ok(Entry { page, start });
            }
            (page_at, above) = (integer(&page, start + 2 * id, id)?, level);
        }
    }

    // Blocks ([MS-PST] 2.2.2.8) ---------------------------------------------

    fn trailer_bytes(&self) -> usize {
        if self.wide { 16 } else { 12 }
    }

    fn extent(&self, block: u64) -> Result<Extent> {
        let (id, key) = (self.id_bytes(), block & !1);
        let entry = self.find(self.block_tree, key)?;
        let at = integer(&entry.page, entry.start + id, id)?;
        let size = short(&entry.page, entry.start + 2 * id)?;
        if size == 0 || size + self.trailer_bytes() > MAX_BLOCK_BYTES {
            return Err(damaged());
        }
        Ok(Extent { id: key, at, size })
    }

    /// A block of ids, which is never encoded.
    fn internal_block(&self, extent: &Extent) -> Result<Vec<u8>> {
        let trailer = self.trailer_bytes();
        let stored = (extent.size + trailer).div_ceil(64) * 64;
        let mut data = self.read_at(extent.at, stored)?;
        let end = stored - trailer;
        let sum_at = end + if self.wide { 4 } else { 8 };
        if extent.id & INTERNAL == 0
            || short(&data, end)? != extent.size
            || long(&data, sum_at)? != checksum(&data[..extent.size])
        {
            return Err(damaged());
        }
        data.truncate(extent.size);
        Ok(data)
    }

    /// The data blocks of the tree `root` in their order, and the size of all of them.
    ///
    /// Only blocks of ids are loaded. The size is that of the blocks themselves,
    /// so a tree or an attachment that declares less gains nothing.
    fn data_tree(&self, root: u64, limit: usize) -> Result<(Vec<u64>, usize)> {
        let (id, mut found, mut total) = (self.id_bytes(), Vec::new(), 0_usize);
        let mut pending = vec![(root, MAX_DATA_LEVELS + 1)];
        while let Some((block, above)) = pending.pop() {
            let extent = self.extent(block)?;
            if extent.id & INTERNAL == 0 {
                total = total.saturating_add(extent.size);
                if total > limit {
                    return Err(PstError::BudgetExceeded);
                }
                found.push(extent.id);
                continue;
            }
            let data = self.internal_block(&extent)?;
            let (kind, level) = (integer(&data, 0, 1)? as u8, integer(&data, 1, 1)? as u8);
            if kind != DATA_TREE_BLOCK || level == 0 || level >= above {
                return Err(damaged());
            }
            if long(&data, 4)? as usize > limit {
                return Err(PstError::BudgetExceeded);
            }
            for index in (0..short(&data, 2)?).rev() {
                pending.push((integer(&data, 8 + index * id, id)?, level));
            }
        }
        Ok((found, total))
    }

    /// Charge the data of the tree `root` and then give its blocks to `take`.
    fn load(&self, root: u64, budget: &mut Budget, mut take: impl FnMut(usize, Vec<u8>)) -> Result<()> {
        let (blocks, total) = self.data_tree(root, budget.remaining())?;
        budget.charge(total)?;
        for block in blocks {
            take(total, (self.data_blocks)(block)?);
        }
        Ok(())
    }

    pub(crate) fn heap(&self, root: u64, budget: &mut Budget) -> Result<Heap> {
        let mut blocks = Vec::new();
        self.load(root, budget, |_total, block| blocks.push(block))?;
        Ok(Heap(blocks))
    }

    // Nodes -----------------------------------------------------------------

    /// A node of the archive itself.
    pub fn node(&self, node_id: u32) -> Result<Node> {
        let (id, entry) = (self.id_bytes(), self.find(self.node_tree, u64::from(node_id))?);
        Ok(Node {
            data: integer(&entry.page, entry.start + id, id)?,
            subnodes: integer(&entry.page, entry.start + 2 * id, id)?,
        })
    }

    /// Level and entries (node id, then one or two block ids) of a block of subnodes.
    fn subnode_block(&self, block: u64, above: u8) -> Result<(u8, Vec<(u32, Node)>)> {
        let (id, data) = (self.id_bytes(), self.internal_block(&self.extent(block)?)?);
        let (kind, level) = (integer(&data, 0, 1)? as u8, integer(&data, 1, 1)? as u8);
        if kind != SUBNODE_BLOCK || level >= above {
            return Err(damaged());
        }
        let size = if level == 0 { 3 * id } else { 2 * id };
        let first = if self.wide { 8 } else { 4 };
        let entries = (0..short(&data, 2)?).map(|index| {
            let start = first + index * size;
            let subnodes = if level == 0 { integer(&data, start + 2 * id, id)? } else { 0 };
            // The upper half of a wide node id has no meaning.
            Ok((long(&data, start)?, Node { data: integer(&data, start + id, id)?, subnodes }))
        });
        Ok((level, entries.collect::<Result<_>>()?))
    }

    /// The subnode `node_id` in the tree that starts at the block `tree`.
    pub fn subnode(&self, tree: u64, node_id: u32) -> Result<Option<Node>> {
        let (mut block, mut above) = (tree, 2);
        while block != 0 {
            let (level, entries) = self.subnode_block(block, above)?;
            if level == 0 {
                return Ok(entries.into_iter().find(|(id, _)| *id == node_id).map(|(_, node)| node));
            }
            let child = entries.into_iter().take_while(|(id, _)| *id <= node_id).last();
            (block, above) = (child.map_or(0, |(_, node)| node.data), level);
        }
        Ok(None)
    }

    /// The first subnode of the type `node_type` in the tree that starts at the block `tree`.
    pub fn subnode_of_type(&self, tree: u64, node_type: u32) -> Result<Option<Node>> {
        let mut pending = if tree == 0 { Vec::new() } else { vec![(tree, 2)] };
        while let Some((block, above)) = pending.pop() {
            let (level, entries) = self.subnode_block(block, above)?;
            if level > 0 {
                pending.extend(entries.into_iter().rev().map(|(_, node)| (node.data, level)));
            } else if let Some((_, node)) = entries.into_iter().find(|(id, _)| id & 0x1F == node_type) {
                return Ok(Some(node));
            }
        }
        Ok(None)
    }

    // Property lists and tables ---------------------------------------------

    /// The property list of `node`, without the values that are not in its heap.
    pub fn properties(&self, node: Node, budget: &mut Budget) -> Result<Properties> {
        let heap = self.heap(node.data, budget)?;
        let records = heap.records()?;
        Ok(Properties { node, heap, records })
    }

    /// One property; None when it is absent, empty or of a type that no mail property has.
    pub fn property(&self, list: &Properties, id: u16, budget: &mut Budget) -> Result<Option<Field>> {
        Ok(match list.records.get(&id) {
            Some((kind::INTEGER16, value)) => Some(Field::Int(i64::from(*value as i16))),
            Some((kind::INTEGER32, value)) => Some(Field::Int(i64::from(*value as i32))),
            Some((kind::BOOLEAN, value)) => Some(Field::Bool(value & 0xFF != 0)),
            Some((kind, value)) if is_stored(*kind) && *value != 0 => {
                if value & 0x1F != 0 {
                    return self.long_value(list.node.subnodes, *value, *kind, budget);
                }
                let item = list.heap.item(*value)?;
                budget.charge(item.len())?;
                Some(decode(*kind, item.to_vec())?)
            }
            _ => None,
        })
    }

    /// A value that is a subnode of its property list or table.
    pub fn long_value(&self, subnodes: u64, node_id: u32, kind: u16, budget: &mut Budget) -> Result<Option<Field>> {
        if !is_stored(kind) {
            return Ok(None);
        }
        let node = self.subnode(subnodes, node_id)?.ok_or_else(damaged)?;
        let mut data = Vec::new();
        self.load(node.data, budget, |total, block| {
            if data.is_empty() {
                data.reserve_exact(total);
            }
            data.extend_from_slice(&block);
        })?;
        decode(kind, data).map(Some)
    }

    /// Read a table context ([MS-PST] 2.3.4) within `budget`, charging heap, rows and overhead up front.
    pub fn table(&self, node: Node, budget: &mut Budget) -> Result<Table> {
        let heap = self.heap(node.data, budget)?;
        // Type, number of columns, four offsets of which the last is the size of a row,
        // the row index, the rows ([MS-PST] 2.3.4.1).
        let info = heap.root(TABLE)?;
        if info.len() < 22 {
            return Err(damaged());
        }
        let col_count = usize::from(info[1]);
        let (end_4, end_2, end_1, row_bytes) = (short(info, 2)?, short(info, 4)?, short(info, 6)?, short(info, 8)?);
        let rows_hnid = long(info, 14)?;
        let bitmap_bytes = col_count.div_ceil(8);
        if end_4 % 4 != 0
            || end_2 % 2 != 0
            || end_4 > end_2
            || end_2 > end_1
            || end_1 > row_bytes
            || row_bytes - end_1 != bitmap_bytes
            || row_bytes < 4
            || info.len() < 22 + 8 * col_count
        {
            return Err(damaged());
        }
        let mut columns = Vec::with_capacity(col_count);
        for index in 0..col_count {
            let base = 22 + 8 * index;
            let prop_type = short(info, base)? as u16;
            let prop_id = short(info, base + 2)? as u16;
            let offset = short(info, base + 4)?;
            let size = usize::from(info[base + 6]);
            let bit = usize::from(info[base + 7]);
            if offset.checked_add(size).is_none_or(|end| end > end_1) || bit >= bitmap_bytes * 8 {
                return Err(damaged());
            }
            columns.push(Column { prop_type, prop_id, offset, size, bit });
        }
        let rows = if rows_hnid == 0 {
            TableRows::Empty
        } else if rows_hnid & 0x1F == 0 {
            let count = heap.item(rows_hnid)?.len() / row_bytes;
            budget.charge(count.saturating_mul(ROW_OVERHEAD))?;
            TableRows::Heap(rows_hnid)
        } else {
            let sub = self.subnode(node.subnodes, rows_hnid)?.ok_or_else(damaged)?;
            let (_blocks, size) = self.data_tree(sub.data, budget.remaining())?;
            budget.charge((size / row_bytes).saturating_mul(ROW_OVERHEAD))?;
            let mut blocks = Vec::new();
            self.load(sub.data, budget, |_total, block| blocks.push(block))?;
            TableRows::Blocks(blocks)
        };
        Ok(Table { heap, subnodes: node.subnodes, end_1, row_bytes, columns, rows })
    }
}

impl Table {
    pub fn rows(&self) -> Vec<&[u8]> {
        match &self.rows {
            TableRows::Empty => Vec::new(),
            TableRows::Heap(hnid) => self.heap.item(*hnid).map_or_else(
                |_| Vec::new(),
                |bytes| bytes.chunks_exact(self.row_bytes).collect(),
            ),
            TableRows::Blocks(blocks) => blocks.iter().flat_map(|b| b.chunks_exact(self.row_bytes)).collect(),
        }
    }

    pub fn row_id(&self, row: &[u8]) -> Result<u32> {
        long(row, 0)
    }

    /// One column value of `row`, charging variable-width heap or subnode bytes before copying or decoding.
    pub fn value(&self, archive: &Archive, row: &[u8], id: u16, budget: &mut Budget) -> Result<Option<Field>> {
        let Some(col) = self.columns.iter().find(|col| col.prop_id == id) else {
            return Ok(None);
        };
        let bitmap = row.get(self.end_1..self.row_bytes).ok_or_else(damaged)?;
        if bitmap[col.bit / 8] & (1_u8 << (7 - (col.bit % 8))) == 0 {
            return Ok(None);
        }
        let cell = row.get(col.offset..col.offset + col.size).ok_or_else(damaged)?;
        match (col.prop_type, col.size) {
            (kind::INTEGER16, 2) => Ok(Some(Field::Int(i64::from(i16::from_le_bytes([cell[0], cell[1]]))))),
            (kind::INTEGER32, 4) => Ok(Some(Field::Int(i64::from(i32::from_le_bytes([
                cell[0], cell[1], cell[2], cell[3],
            ]))))),
            (kind::BOOLEAN, 1) => Ok(Some(Field::Bool(cell[0] != 0))),
            (kind::INTEGER64 | kind::TIME, 8) => Ok(Some(Field::Int(integer(cell, 0, 8)? as i64))),
            (prop_type, 4) if is_stored(prop_type) => {
                let hnid = long(cell, 0)?;
                if hnid == 0 {
                    return Ok(None);
                }
                if hnid & 0x1F != 0 {
                    return archive.long_value(self.subnodes, hnid, prop_type, budget);
                }
                let item = self.heap.item(hnid)?;
                budget.charge(item.len())?;
                decode(prop_type, item.to_vec()).map(Some)
            }
            _ => Ok(None),
        }
    }

    pub fn fields(
        &self,
        archive: &Archive,
        row: &[u8],
        wanted: &[(u16, &'static str)],
        budget: &mut Budget,
    ) -> Result<crate::Fields> {
        let mut fields = crate::Fields::new();
        for (id, name) in wanted {
            fields.extend(self.value(archive, row, *id, budget)?.map(|value| (*name, value)));
        }
        Ok(fields)
    }
}

#[cfg(test)]
mod tests {
    use std::path::PathBuf;

    use super::*;
    use crate::{
        fixture::{text, Mail, Value, Writer, TOP_FOLDER},
        Limits,
    };

    fn empty_pst() -> PathBuf {
        Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/data/Empty.pst")
    }

    /// An archive whose data blocks are not read.
    fn open(path: &Path, wide: bool) -> Archive {
        Archive::new(path, wide, Box::new(|_| panic!("a data block was read"))).unwrap()
    }

    fn budget(max_bytes: usize) -> Budget {
        Budget::new(Limits { max_bytes, max_parts: 0, max_depth: 0, max_embedded: 0 })
    }

    #[test]
    fn finds_nodes() {
        let archive = open(&empty_pst(), true);
        // The message store node, and a node that does not exist.
        let store = archive.node(0x21).unwrap();
        assert_eq!(store, Node { data: 0x108, subnodes: 0 });
        assert!(archive.node(0x20_0004).is_err());
    }

    #[test]
    fn finds_nodes_in_trees_of_several_levels() {
        for wide in [true, false] {
            let mut writer = Writer::new(wide);
            let mail = Mail { fields: vec![(0x0037, text("Hi"))], ..Default::default() };
            let nodes: Vec<u32> = (0..600).map(|_| writer.mail(TOP_FOLDER, Vec::new(), &mail)).collect();
            // The table of one folder is not long enough for them.
            writer.folders.get_mut(&TOP_FOLDER).unwrap().2.clear();
            let file = writer.write("levels.pst");
            let archive = open(&file, wide);
            let root = archive.page(archive.node_tree).unwrap();
            assert!(root[if wide { 491 } else { 499 }] > 0);
            let found: Vec<u64> = nodes.iter().map(|node| archive.node(*node).unwrap().data).collect();
            assert!(found.windows(2).all(|pair| pair[0] < pair[1]));
            for missing in [0, 0x22, 0x20_0005, u32::MAX] {
                assert_eq!(archive.node(missing).unwrap_err(), PstError::Unreadable);
            }
        }
    }

    #[test]
    fn a_page_that_leads_to_itself_ends() {
        for wide in [true, false] {
            let mut writer = Writer::new(wide);
            let file = writer.write("loop.pst");
            let root = open(&file, wide).node_tree;
            let (meta, id) = if wide { (488, 8) } else { (496, 4) };
            let at = root as usize;
            let change = |changes: &[(usize, &[u8])]| {
                let mut data = writer.data.clone();
                for (offset, bytes) in changes {
                    data[at + offset..at + offset + bytes.len()].copy_from_slice(bytes);
                }
                let file = crate::fixture::Archive::new("loop.pst", &data);
                let found = open(&file, wide).node(0x21);
                found
            };
            assert!(change(&[]).is_ok());
            let own = root.to_le_bytes();
            // Its own child on a level above 0, a level that is too high, entries that
            // are too short or too many for the page, and no entry at all.
            let size = 4 * id as u8;
            for changes in [
                vec![(meta + 3, &[1][..]), (2 * id, &own[..id])],
                vec![(meta + 3, &[MAX_LEVELS][..])],
                vec![(meta + 2, &[2 * id as u8][..])],
                vec![(meta, &[255, 255, size][..])],
                vec![(meta, &[0][..])],
            ] {
                assert_eq!(change(&changes).unwrap_err(), PstError::Unreadable, "{wide} {changes:?}");
            }
        }
    }

    #[test]
    fn data_trees_are_checked_before_data_is_read() {
        for wide in [true, false] {
            let mut writer = Writer::new(wide);
            let (first, second) = (writer.block(&[1; 8000], false), writer.block(&[2; 50], false));
            let good = writer.tree(1, &[first, second], 8050);
            let high = writer.tree(2, &[good, good], 16_100);
            let higher = writer.tree(3, &[high], 16_100);
            let flat = writer.tree(0, &[first], 8000);
            let same = writer.tree(1, &[good], 8050);
            let declared = writer.tree(1, &[second], 1_000_000);
            let missing = writer.tree(1, &[0x7000], 10);
            let short = writer.block(&[1, 1, 200, 0, 1, 0, 0, 0], true);
            let other = writer.block(&[2, 1, 0, 0, 0, 0, 0, 0], true);
            let file = writer.write("trees.pst");
            let archive = open(&file, wide);
            let measure = |tree, limit| archive.data_tree(tree, limit).map(|(blocks, size)| (blocks.len(), size));
            assert_eq!(measure(first, 8000), Ok((1, 8000)));
            assert_eq!(measure(good, 8050), Ok((2, 8050)));
            assert_eq!(measure(high, 20_000), Ok((4, 16_100)));
            for (tree, limit) in [(first, 7999), (good, 8049), (high, 16_099), (declared, 999_999)] {
                assert_eq!(measure(tree, limit), Err(PstError::BudgetExceeded));
                // Nothing is charged for what is refused, and no data block is read.
                let mut budget = budget(limit);
                assert_eq!(archive.load(tree, &mut budget, |_, _| {}), Err(PstError::BudgetExceeded));
                assert_eq!(budget.remaining(), limit);
            }
            for tree in [higher, flat, same, missing, short, other, 0] {
                assert_eq!(measure(tree, 1 << 20), Err(PstError::Unreadable), "{wide} {tree:#x}");
            }
        }
    }

    #[test]
    fn a_damaged_block_of_ids_is_an_error() {
        for wide in [true, false] {
            let mut writer = Writer::new(wide);
            let block = writer.block(&[1; 50], false);
            let tree = writer.tree(1, &[block], 50);
            let file = writer.write("sum.pst");
            let at = open(&file, wide).extent(tree).unwrap().at as usize;
            assert!(open(&file, wide).data_tree(tree, 100).is_ok());
            // A bit of an unused byte, which only the checksum covers.
            let mut data = writer.data.clone();
            data[at + 7] ^= 1;
            let file = crate::fixture::Archive::new("sum.pst", &data);
            assert_eq!(open(&file, wide).data_tree(tree, 1 << 30).unwrap_err(), PstError::Unreadable);
        }
    }

    #[test]
    fn subnodes_of_subnodes() {
        for wide in [true, false] {
            let mut writer = Writer::new(wide);
            let leaves: Vec<u64> = (0..3)
                .map(|leaf| writer.subnodes(&(0..4).map(|at| (0x100 * leaf + 0x20 * at + 5, (at.into(), 0))).collect()))
                .collect();
            let mut data = [&[2, 1, 3, 0][..], if wide { &[0; 4] } else { &[] }].concat();
            for (leaf, block) in leaves.iter().enumerate() {
                for part in [0x100 * leaf as u64 + 5, *block] {
                    data.extend(&part.to_le_bytes()[..if wide { 8 } else { 4 }]);
                }
            }
            let tree = writer.block(&data, true);
            data[1] = 2;
            let high = writer.block(&data, true);
            let file = writer.write("subnodes.pst");
            let archive = open(&file, wide);
            for leaf in 0..3 {
                for at in 0..4 {
                    let found = archive.subnode(tree, 0x100 * leaf + 0x20 * at + 5).unwrap();
                    assert_eq!(found, Some(Node { data: at.into(), subnodes: 0 }));
                }
            }
            assert_eq!(archive.subnode(tree, 0x1F), Ok(None));
            assert_eq!(archive.subnode(tree, 1), Ok(None));
            assert_eq!(archive.subnode(0, 5), Ok(None));
            assert!(archive.subnode_of_type(tree, 5).unwrap().is_some());
            assert_eq!(archive.subnode_of_type(tree, 4), Ok(None));
            assert_eq!(archive.subnode(high, 5), Err(PstError::Unreadable));
        }
    }

    #[test]
    fn a_damaged_heap_is_an_error() {
        for heap in [&b""[..], &[0; 64], &[0xFF; 64], &[12, 0, 0xEC, 0xBC, 0x20, 0, 0, 0, 0, 0, 0, 0, 1, 0, 0, 0, 0xFF, 0xFF, 0, 0]] {
            assert!(Heap(vec![heap.to_vec()]).records().is_err());
        }
        assert!(Heap(Vec::new()).records().is_err());
    }

    #[test]
    fn a_property_list_of_several_levels() {
        // Items: the tree, the index, two lists of records.
        let build = |levels: u8, index: [u8; 12]| {
            let records = |id: u8| [id, 0, 3, 0, id, 0, 0, 0];
            let items = [&[0xB5, 2, 6, levels, 0x40, 0, 0, 0][..], &index, &records(1), &records(2)];
            let mut block = vec![0, 0, 0xEC, 0xBC, 0x20, 0, 0, 0, 0, 0, 0, 0];
            let mut map = vec![4, 0, 0, 0, 12, 0];
            for item in items {
                block.extend(item);
                map.extend((block.len() as u16).to_le_bytes());
            }
            block[0] = block.len() as u8;
            block.extend(map);
            Heap(vec![block]).records()
        };
        let index = [1, 0, 0x60, 0, 0, 0, 2, 0, 0x80, 0, 0, 0];
        let records = build(1, index).unwrap();
        assert_eq!(records.into_iter().collect::<Vec<_>>(), [(1, (3, 1)), (2, (3, 2))]);
        // An index that leads to itself repeats its keys and is rejected.
        let own = [1, 0, 0x40, 0, 0, 0, 2, 0, 0x40, 0, 0, 0];
        assert!(build(MAX_LEVELS, own).is_err());
        assert!(build(MAX_LEVELS + 1, own).is_err() && build(255, own).is_err());
        assert!(build(1, [0xFF; 12]).is_err());
    }

    #[test]
    fn a_table_is_charged_with_its_rows() {
        let mut writer = Writer::new(true);
        let people = (0..50).map(|_| vec![(0x0C15, Value::Int(1))]).collect();
        let node = writer.mail(TOP_FOLDER, Vec::new(), &Mail { recipients: people, ..Default::default() });
        let file = writer.write("table.pst");
        let blocks = <crate::UnicodeFlavor as crate::Flavor>::data_blocks(&file).unwrap();
        let archive = Archive::new(&file, true, blocks).unwrap();
        let table = archive.subnode_of_type(archive.node(node).unwrap().subnodes, 0x12).unwrap().unwrap();
        let mut budget = budget(1 << 20);
        archive.table(table, &mut budget).unwrap();
        assert!((1 << 20) - budget.remaining() > 50 * ROW_OVERHEAD);
        // A property list is no table, and a table no property list.
        assert!(archive.table(archive.node(node).unwrap(), &mut budget).is_err());
        assert!(archive.properties(table, &mut budget).is_err());
    }
}
