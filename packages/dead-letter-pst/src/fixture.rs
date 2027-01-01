//! Writes small archives for the tests, Unicode and ANSI, from nothing.
//!
//! They follow [MS-PST] as far as a reader goes: without allocation maps, and
//! with data that is not encoded. Nothing here checks what it writes, so a test
//! can describe an archive that contradicts itself.

use std::{
    collections::BTreeMap,
    fs::OpenOptions,
    io::{ErrorKind, Write},
    path::{Path, PathBuf},
    sync::atomic::{AtomicU32, Ordering},
};

use crate::raw::checksum;

pub const TOP_FOLDER: u32 = 0x8022;
const MAX_DATA: usize = 8176;

#[derive(Clone, Debug)]
pub enum Value {
    Int(i32),
    Flag(bool),
    Text(String),
    Ansi(Vec<u8>),
    Data(Vec<u8>),
    /// The node id of an attached message, as property 0x3701.
    Object(u32),
    /// Type and stored value, as they are.
    Raw(u16, u32),
    /// The value is this data tree, which is written already: type and block.
    Tree(u16, u64),
}

impl Value {
    fn kind(&self) -> u16 {
        match self {
            Self::Int(_) => 0x03,
            Self::Flag(_) => 0x0B,
            Self::Text(_) => 0x1F,
            Self::Ansi(_) => 0x1E,
            Self::Data(_) => 0x102,
            Self::Object(_) => 0x0D,
            Self::Raw(kind, _) | Self::Tree(kind, _) => *kind,
        }
    }

    fn bytes(&self) -> Vec<u8> {
        match self {
            Self::Text(text) => text.encode_utf16().flat_map(u16::to_le_bytes).collect(),
            Self::Ansi(data) | Self::Data(data) => data.clone(),
            Self::Object(node) => [node.to_le_bytes(), [0; 4]].concat(),
            _ => unreachable!(),
        }
    }
}

pub fn text(value: &str) -> Value {
    Value::Text(value.into())
}

type Values = Vec<(u16, Value)>;
type Nodes = BTreeMap<u32, (u64, u64)>;

/// A heap in one block ([MS-PST] 2.3.1).
#[derive(Default)]
struct Heap(Vec<Vec<u8>>);

impl Heap {
    fn add(&mut self, data: Vec<u8>) -> u32 {
        if data.is_empty() {
            return 0;
        }
        self.0.push(data);
        (self.0.len() as u32) << 5
    }

    fn tree(&mut self, key: u8, value: u8, records: Vec<u8>) -> u32 {
        let root = self.add(records);
        self.add([&[0xB5, key, value, 0][..], &root.to_le_bytes()].concat())
    }

    fn finish(self, client: u8, root: u32) -> Vec<u8> {
        let size: usize = self.0.iter().map(Vec::len).sum();
        let mut data = ((12 + size + size % 2) as u16).to_le_bytes().to_vec();
        data.extend([0xEC, client]);
        data.extend(root.to_le_bytes());
        data.extend([0; 4]);
        let mut map = [(self.0.len() as u16).to_le_bytes(), [0; 2], 12_u16.to_le_bytes()].concat();
        for item in self.0 {
            data.extend(item);
            map.extend((data.len() as u16).to_le_bytes());
        }
        data.resize(data.len() + data.len() % 2, 0);
        data.extend(map);
        assert!(data.len() <= MAX_DATA);
        data
    }
}

/// An attachment: its row, its own properties, and the message it holds.
#[derive(Clone, Default)]
pub struct File {
    pub row: Values,
    pub own: Values,
    pub message: Option<Mail>,
    pub keep_duplicates: bool,
}

#[derive(Clone, Default)]
pub struct Mail {
    pub fields: Values,
    pub recipients: Vec<Values>,
    pub files: Vec<File>,
}

pub struct Writer {
    wide: bool,
    pub data: Vec<u8>,
    nodes: BTreeMap<u32, (u64, u64)>,
    blocks: BTreeMap<u64, (u64, usize)>,
    next_block: u64,
    next_subnode: u32,
    /// Extra properties written onto the message store node (0x21).
    pub store_fields: Values,
    /// The folders in each folder, and the rows of its items.
    pub folders: BTreeMap<u32, (String, Vec<u32>, Vec<(u32, Values)>)>,
}

impl Writer {
    pub fn new(wide: bool) -> Self {
        Self {
            wide,
            data: vec![0; 1024],
            nodes: BTreeMap::new(),
            blocks: BTreeMap::new(),
            next_block: 0x100,
            next_subnode: 0x400,
            store_fields: Vec::new(),
            folders: BTreeMap::from([(TOP_FOLDER, (String::new(), Vec::new(), Vec::new()))]),
        }
    }

    fn id(&self, value: u64) -> Vec<u8> {
        value.to_le_bytes()[..if self.wide { 8 } else { 4 }].to_vec()
    }

    // Blocks ([MS-PST] 2.2.2.8) ---------------------------------------------

    pub fn block(&mut self, data: &[u8], internal: bool) -> u64 {
        let id = self.next_block | u64::from(internal) << 1;
        self.next_block += 4;
        self.data.resize(self.data.len().next_multiple_of(64), 0);
        let (at, trailer) = (self.data.len(), if self.wide { 16 } else { 12 });
        self.data.extend(data);
        self.data.resize(at + (data.len() + trailer).next_multiple_of(64) - trailer, 0);
        self.data.extend((data.len() as u16).to_le_bytes());
        self.data.extend([0; 2]);
        let (id_bytes, sum) = (self.id(id), checksum(data).to_le_bytes().to_vec());
        self.data.extend(if self.wide { [sum, id_bytes] } else { [id_bytes, sum] }.concat());
        self.blocks.insert(id, (at as u64, data.len()));
        id
    }

    /// A block of block ids, which declares `size` bytes of data.
    pub fn tree(&mut self, level: u8, blocks: &[u64], size: u32) -> u64 {
        let mut data = vec![1, level];
        data.extend((blocks.len() as u16).to_le_bytes());
        data.extend(size.to_le_bytes());
        data.extend(blocks.iter().flat_map(|block| self.id(*block)));
        self.block(&data, true)
    }

    pub fn long_data(&mut self, data: &[u8]) -> u64 {
        let blocks: Vec<u64> = data.chunks(MAX_DATA).map(|part| self.block(part, false)).collect();
        if let [block] = blocks[..] { block } else { self.tree(1, &blocks, data.len() as u32) }
    }

    pub fn subnodes(&mut self, nodes: &Nodes) -> u64 {
        if nodes.is_empty() {
            return 0;
        }
        let mut data = [&[2, 0][..], &(nodes.len() as u16).to_le_bytes()].concat();
        data.resize(if self.wide { 8 } else { 4 }, 0);
        for (node, (own, below)) in nodes {
            data.extend([u64::from(*node), *own, *below].iter().flat_map(|value| self.id(*value)));
        }
        self.block(&data, true)
    }

    pub fn subnode_id(&mut self, node_type: u32) -> u32 {
        self.next_subnode += 1;
        self.next_subnode << 5 | node_type
    }

    // Property lists and tables ([MS-PST] 2.3.3 and 2.3.4) --------------------

    /// What stands in the record or the row; a long value becomes one of `nodes`.
    fn stored(&mut self, value: &Value, heap: &mut Heap, nodes: &mut Nodes) -> u32 {
        let tree = match value {
            Value::Int(number) => return *number as u32,
            Value::Flag(flag) => return u32::from(*flag),
            Value::Raw(_, stored) => return *stored,
            Value::Tree(_, block) => *block,
            _ => {
                let data = value.bytes();
                if data.len() <= 1000 {
                    return heap.add(data);
                }
                self.long_data(&data)
            }
        };
        let id = self.subnode_id(0x1F);
        nodes.insert(id, (tree, 0));
        id
    }

    fn properties(&mut self, values: &Values, nodes: Nodes) -> (u64, u64) {
        self.properties_raw(values, nodes, false)
    }

    fn properties_raw(&mut self, values: &Values, mut nodes: Nodes, keep_duplicates: bool) -> (u64, u64) {
        let mut heap = Heap::default();
        let flat: Vec<u8> = if keep_duplicates {
            let mut entries = Vec::new();
            for (id, value) in values {
                let stored = self.stored(value, &mut heap, &mut nodes);
                entries.push((*id, [&id.to_le_bytes()[..], &value.kind().to_le_bytes(), &stored.to_le_bytes()].concat()));
            }
            entries.sort_by_key(|(id, _)| *id);
            entries.into_iter().flat_map(|(_, bytes)| bytes).collect()
        } else {
            let mut records = BTreeMap::new();
            for (id, value) in values {
                let stored = self.stored(value, &mut heap, &mut nodes);
                records.insert(*id, [&id.to_le_bytes()[..], &value.kind().to_le_bytes(), &stored.to_le_bytes()].concat());
            }
            records.into_values().flatten().collect()
        };
        let root = heap.tree(2, 6, flat);
        (self.block(&heap.finish(0xBC, root), false), self.subnodes(&nodes))
    }

    fn table(&mut self, rows: &[(u32, Values)]) -> (u64, u64) {
        let (mut heap, mut nodes) = (Heap::default(), Nodes::new());
        let mut columns: BTreeMap<(u16, u16), (usize, usize)> = BTreeMap::new();
        let found: BTreeMap<u16, u16> =
            rows.iter().flat_map(|(_, values)| values).map(|(id, value)| (*id, value.kind())).collect();
        // All values have 4 bytes, but for flags with 1, which come last.
        let (flags, others): (Vec<_>, Vec<_>) = found.into_iter().partition(|(_, kind)| *kind == 0x0B);
        let others = [(0x67F2, 3), (0x67F3, 3)].into_iter().chain(others);
        let mut end4 = 0;
        for (bit, (id, kind)) in others.enumerate() {
            columns.insert((id, kind), (end4, bit));
            end4 += 4;
        }
        let end1 = end4 + flags.len();
        for (position, (id, kind)) in flags.into_iter().enumerate() {
            columns.insert((id, kind), (end4 + position, end4 / 4 + position));
        }
        let row_bytes = end1 + columns.len().div_ceil(8);
        let (mut matrix, mut index) = (Vec::new(), Vec::new());
        for (number, (row_id, values)) in rows.iter().enumerate() {
            let mut row = vec![0; row_bytes];
            let own = [(0x67F2, Value::Int(*row_id as i32)), (0x67F3, Value::Int(1))];
            for (id, value) in own.iter().chain(values) {
                let stored = self.stored(value, &mut heap, &mut nodes).to_le_bytes();
                let (at, bit) = columns[&(*id, value.kind())];
                let size = if value.kind() == 0x0B { 1 } else { 4 };
                row[at..at + size].copy_from_slice(&stored[..size]);
                row[end1 + bit / 8] |= 0x80 >> (bit % 8);
            }
            matrix.extend(row);
            index.extend(row_id.to_le_bytes());
            index.extend(&(number as u32).to_le_bytes()[..if self.wide { 4 } else { 2 }]);
        }
        let row_index = heap.tree(4, if self.wide { 4 } else { 2 }, index);
        let mut info = vec![0x7C, columns.len() as u8];
        info.extend([end4, end4, end1, row_bytes].iter().flat_map(|end| (*end as u16).to_le_bytes()));
        info.extend(row_index.to_le_bytes());
        info.extend(heap.add(matrix).to_le_bytes());
        info.extend([0; 4]);
        for ((id, kind), (at, bit)) in &columns {
            info.extend([*kind, *id, *at as u16].iter().flat_map(|part| part.to_le_bytes()));
            info.extend([if *kind == 0x0B { 1 } else { 4 }, *bit as u8]);
        }
        let root = heap.add(info);
        (self.block(&heap.finish(0x7C, root), false), self.subnodes(&nodes))
    }

    // Messages and folders ([MS-PST] 2.4) -------------------------------------

    fn message(&mut self, mail: &Mail) -> (u64, u64) {
        let mut nodes = Nodes::new();
        let recipients: Vec<_> =
            mail.recipients.iter().enumerate().map(|(id, values)| (id as u32, values.clone())).collect();
        nodes.insert(0x692, self.table(&recipients));
        let mut rows = Vec::new();
        for file in &mail.files {
            let (mut own, mut below) = (file.own.clone(), Nodes::new());
            if let Some(inner) = &file.message {
                let id = self.subnode_id(0x04);
                below.insert(id, self.message(inner));
                own.push((0x3701, Value::Object(id)));
            }
            let id = self.subnode_id(0x05);
            nodes.insert(id, self.properties_raw(&own, below, file.keep_duplicates));
            rows.push((id, file.row.clone()));
        }
        if !rows.is_empty() {
            nodes.insert(0x671, self.table(&rows));
        }
        self.properties(&mail.fields, nodes)
    }

    /// Add a folder to `parents`, more than one of which make a damaged archive.
    pub fn folder(&mut self, name: &str, parents: &[u32]) -> u32 {
        let id = TOP_FOLDER + 0x20 * self.folders.len() as u32;
        self.folders.insert(id, (name.into(), Vec::new(), Vec::new()));
        for parent in parents {
            self.folders.get_mut(parent).unwrap().1.push(id);
        }
        id
    }

    /// Add an item, whose folder lists it with the values of `row`.
    pub fn mail(&mut self, folder: u32, row: Values, mail: &Mail) -> u32 {
        let items: usize = self.folders.values().map(|(_, _, items)| items.len()).sum();
        let id = 0x20_0004 + 0x20 * items as u32;
        let node = self.message(mail);
        self.nodes.insert(id, node);
        self.folders.get_mut(&folder).unwrap().2.push((id, row));
        id
    }

    // The file ----------------------------------------------------------------

    /// Write a B-tree and return the id and offset of its root page.
    fn pages(&mut self, page_type: u8, mut entries: Vec<Vec<u8>>) -> (u64, u64) {
        let meta = if self.wide { 488 } else { 496 };
        for level in 0.. {
            let size = entries[0].len();
            let mut above = Vec::new();
            for part in entries.chunks(meta / size) {
                self.data.resize(self.data.len().next_multiple_of(512), 0);
                let (at, id) = (self.data.len() as u64, self.next_block);
                self.next_block += 4;
                let mut page = part.concat();
                page.resize(meta, 0);
                page.extend([part.len() as u8, (meta / size) as u8, size as u8, level]);
                page.resize(if self.wide { 496 } else { 500 }, 0);
                let (sum, id_bytes) = (checksum(&page).to_le_bytes().to_vec(), self.id(id));
                page.extend([page_type, page_type, 0, 0]);
                page.extend(if self.wide { [sum, id_bytes] } else { [id_bytes, sum] }.concat());
                self.data.extend(page);
                above.push([part[0][..self.id(0).len()].to_vec(), self.id(id), self.id(at)].concat());
                if entries.len() <= meta / size {
                    return (id, at);
                }
            }
            entries = above;
        }
        unreachable!()
    }

    pub fn write(&mut self, name: &str) -> Archive {
        let key = vec![7; 16];
        let top = [&[0; 4][..], &key, &TOP_FOLDER.to_le_bytes()].concat();
        let mut store = vec![(0x0FF9, Value::Data(key)), (0x3001, text("Store")), (0x35E0, Value::Data(top))];
        store.extend(self.store_fields.clone());
        let store = self.properties(&store, Nodes::new());
        self.nodes.insert(0x21, store);
        for (id, (name, folders, items)) in self.folders.clone() {
            let values = vec![
                (0x3001, text(&name)),
                (0x3602, Value::Int(items.len() as i32)),
                (0x3603, Value::Int(0)),
                (0x360A, Value::Flag(!folders.is_empty())),
            ];
            let list = self.properties(&values, Nodes::new());
            let folders: Vec<_> = folders.iter().map(|folder| (*folder, Vec::new())).collect();
            let tables = [(0x0D, self.table(&folders)), (0x0E, self.table(&items))];
            self.nodes.insert(id, list);
            self.nodes.extend(tables.map(|(node_type, table)| (id & !0x1F | node_type, table)));
        }
        let nodes = self.nodes.iter().map(|(id, (data, below))| {
            let mut entry = [u64::from(*id), *data, *below].iter().flat_map(|part| self.id(*part)).collect::<Vec<_>>();
            entry.resize(if self.wide { 32 } else { 16 }, 0);
            entry
        });
        let nodes = nodes.collect();
        let nodes = self.pages(0x81, nodes);
        let blocks = self.blocks.iter().map(|(id, (at, size))| {
            let mut entry = [self.id(*id), self.id(*at), (*size as u16).to_le_bytes().to_vec(), vec![2, 0]].concat();
            entry.resize(if self.wide { 24 } else { 12 }, 0);
            entry
        });
        let blocks = blocks.collect();
        let blocks = self.pages(0x80, blocks);

        // [MS-PST] 2.2.2.6
        let (version, root, sentinel) = if self.wide { (23, 216, 512) } else { (15, 184, 460) };
        self.data[..4].copy_from_slice(b"!BDN");
        self.data[8..16].copy_from_slice(&[b'S', b'M', version, 0, 19, 0, 1, 1]);
        let trees = [nodes.0, nodes.1, blocks.0, blocks.1].iter().flat_map(|part| self.id(*part)).collect::<Vec<_>>();
        self.data[root..root + trees.len()].copy_from_slice(&trees);
        self.data[sentinel] = 0x80;
        let sum = checksum(&self.data[8..479]).to_le_bytes();
        self.data[4..8].copy_from_slice(&sum);
        if self.wide {
            let sum = checksum(&self.data[8..524]).to_le_bytes();
            self.data[524..528].copy_from_slice(&sum);
        }
        Archive::new(name, &self.data)
    }
}

/// A file that is removed again.
pub struct Archive(PathBuf);

impl Archive {
    pub fn new(name: &str, data: &[u8]) -> Self {
        static COUNT: AtomicU32 = AtomicU32::new(0);
        let dir = std::env::temp_dir();
        loop {
            let number = COUNT.fetch_add(1, Ordering::Relaxed);
            let path = dir.join(format!("dead-letter-pst-{}-{number}-{name}", std::process::id()));
            match OpenOptions::new().write(true).create_new(true).open(&path) {
                Ok(mut file) => {
                    file.write_all(data).unwrap();
                    return Self(path);
                }
                Err(err) if err.kind() == ErrorKind::AlreadyExists => continue,
                Err(err) => panic!("failed to create test archive {}: {err}", path.display()),
            }
        }
    }
}

impl std::ops::Deref for Archive {
    type Target = Path;

    fn deref(&self) -> &Path {
        &self.0
    }
}

impl Drop for Archive {
    fn drop(&mut self) {
        let _ = std::fs::remove_file(&self.0);
    }
}
