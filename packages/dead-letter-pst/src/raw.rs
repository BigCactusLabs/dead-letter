//! The few structures of a PST file that `outlook-pst` does not give out.
//!
//! An attached message is a subnode of its attachment ([MS-PST] 2.3.3.5 and
//! 2.4.6.2.2). The pinned `outlook-pst` looks for it among the subnodes of the
//! outer message, where Outlook does not put it. [`Archive`] finds the node, and
//! [`Archive::view`] gives `outlook-pst` a read-only view of the file in which
//! that node stands in the place of the outer message.
//!
//! Every read has a fixed maximum size, and every walk goes down a fixed number
//! of levels at most, so a cycle in the file always ends.

use std::{
    fs::File,
    io::{self, Read, Seek, SeekFrom},
    path::{Path, PathBuf},
};

const PAGE_BYTES: usize = 512;
/// Deeper trees are damaged: each level has at least two entries.
const MAX_LEVELS: u8 = 8;
const SUBNODE_BLOCK: u8 = 2;
const HEAP_SIGNATURE: u8 = 0xEC;
const TREE_SIGNATURE: u8 = 0xB5;
const ATTACH_DATA: u16 = 0x3701;
const OBJECT_TYPE: u16 = 0x000D;

/// The blocks of a node: its data and the tree of its own subnodes (0 for none).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Node {
    pub data: u64,
    pub subnodes: u64,
}

/// One file, and where its two B-trees start.
pub struct Archive {
    path: PathBuf,
    /// Unicode files have 8-byte ids and offsets, ANSI files 4-byte ones.
    wide: bool,
    node_tree: u64,
    block_tree: u64,
}

struct Entry {
    page_at: u64,
    page: Vec<u8>,
    /// Where the entry starts in `page`.
    start: usize,
}

fn damaged() -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, "damaged PST structure")
}

/// A little-endian integer of `size` bytes at `start`.
fn integer(data: &[u8], start: usize, size: usize) -> io::Result<u64> {
    let bytes = data.get(start..start.saturating_add(size)).ok_or_else(damaged)?;
    Ok(bytes.iter().rev().fold(0, |value, byte| value << 8 | u64::from(*byte)))
}

fn short(data: &[u8], start: usize) -> io::Result<usize> {
    Ok(integer(data, start, 2)? as usize)
}

/// The checksum of [MS-PST] 5.3.
fn checksum(data: &[u8]) -> u32 {
    data.iter().fold(0, |sum, byte| {
        (0..8).fold(sum ^ u32::from(*byte), |sum, _| sum >> 1 ^ (0xEDB8_8320 & (sum & 1).wrapping_neg()))
    })
}

impl Archive {
    pub fn new(path: &Path, wide: bool) -> io::Result<Self> {
        let mut archive = Self { path: path.to_owned(), wide, node_tree: 0, block_tree: 0 };
        let header = archive.read_at(0, 248)?;
        let (nodes, blocks) = if wide { (224, 240) } else { (188, 196) };
        archive.node_tree = integer(&header, nodes, archive.id_bytes())?;
        archive.block_tree = integer(&header, blocks, archive.id_bytes())?;
        Ok(archive)
    }

    fn id_bytes(&self) -> usize {
        if self.wide { 8 } else { 4 }
    }

    fn read_at(&self, start: u64, size: usize) -> io::Result<Vec<u8>> {
        let mut file = File::open(&self.path)?;
        file.seek(SeekFrom::Start(start))?;
        let mut data = vec![0; size];
        file.read_exact(&mut data)?;
        Ok(data)
    }

    /// The leaf entry for `key` in the B-tree whose root page is at `root`.
    fn find(&self, root: u64, key: u64) -> io::Result<Entry> {
        let id = self.id_bytes();
        let (meta, mut page_at, mut above) = (if self.wide { 488 } else { 496 }, root, MAX_LEVELS);
        loop {
            let page = self.read_at(page_at, PAGE_BYTES)?;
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
                return Ok(Entry { page_at, page, start });
            }
            (page_at, above) = (integer(&page, start + 2 * id, id)?, level);
        }
    }

    /// A node of the archive itself.
    pub fn node(&self, node_id: u32) -> io::Result<Node> {
        let (id, entry) = (self.id_bytes(), self.find(self.node_tree, u64::from(node_id))?);
        Ok(Node {
            data: integer(&entry.page, entry.start + id, id)?,
            subnodes: integer(&entry.page, entry.start + 2 * id, id)?,
        })
    }

    /// The subnode `node_id` in the tree that starts at the block `tree`.
    pub fn subnode(&self, tree: u64, node_id: u32) -> io::Result<Option<Node>> {
        let (id, mut block_id, mut above) = (self.id_bytes(), tree, 2);
        while block_id != 0 {
            let entry = self.find(self.block_tree, block_id & !1)?;
            let at = integer(&entry.page, entry.start + id, id)?;
            let block = self.read_at(at, short(&entry.page, entry.start + 2 * id)?)?;
            let (kind, level) = (integer(&block, 0, 1)? as u8, integer(&block, 1, 1)? as u8);
            if kind != SUBNODE_BLOCK || level >= above {
                return Err(damaged());
            }
            let size = if level == 0 { 3 * id } else { 2 * id };
            let (first, mut child) = (if self.wide { 8 } else { 4 }, 0);
            for index in 0..short(&block, 2)? {
                let start = first + index * size;
                // The upper half of a wide node id has no meaning.
                let found = integer(&block, start, 4)?;
                if level == 0 && found == u64::from(node_id) {
                    return Ok(Some(Node {
                        data: integer(&block, start + id, id)?,
                        subnodes: integer(&block, start + 2 * id, id)?,
                    }));
                }
                if level > 0 && found <= u64::from(node_id) {
                    child = integer(&block, start + id, id)?;
                }
            }
            (block_id, above) = (child, level);
        }
        Ok(None)
    }

    /// The file, with the node `node_id` of the archive replaced by `node`.
    pub fn view(&self, node_id: u32, node: Node) -> io::Result<View> {
        let (id, entry) = (self.id_bytes(), self.find(self.node_tree, u64::from(node_id))?);
        let mut page = entry.page;
        for (position, value) in [(1, node.data), (2, node.subnodes)] {
            let start = entry.start + position * id;
            page[start..start + id].copy_from_slice(&value.to_le_bytes()[..id]);
        }
        // Unicode: type, signature, checksum, id. ANSI: type, signature, id, checksum.
        let (end, sum_at) = if self.wide { (496, 500) } else { (500, 508) };
        let sum = checksum(&page[..end]).to_le_bytes();
        page[sum_at..sum_at + 4].copy_from_slice(&sum);
        Ok(View { file: File::open(&self.path)?, page_at: entry.page_at, page, position: 0 })
    }
}

/// The node id of the message that an attachment holds, from the decoded data of the attachment.
///
/// Only a property list in one heap block is read, as that of an attachment is.
pub fn attached_message(heap: &[u8]) -> io::Result<u32> {
    let allocation = |heap_id: u64| -> io::Result<&[u8]> {
        // Node type 0 in the low bits, and the block number above 16 bits.
        if heap_id & 0x1F != 0 || heap_id >> 16 != 0 || heap_id == 0 {
            return Err(damaged());
        }
        let (map, index) = (short(heap, 0)?, (heap_id >> 5) as usize);
        if index > short(heap, map)? {
            return Err(damaged());
        }
        let bounds = map + 2 + 2 * index;
        heap.get(short(heap, bounds)?..short(heap, bounds + 2)?).ok_or_else(damaged)
    };
    if heap.get(2) != Some(&HEAP_SIGNATURE) {
        return Err(damaged());
    }
    let tree = allocation(integer(heap, 4, 4)?)?;
    // Type, key size, value size, index levels.
    if tree.get(..4) != Some(&[TREE_SIGNATURE, 2, 6, 0]) {
        return Err(damaged());
    }
    for record in allocation(integer(tree, 4, 4)?)?.chunks_exact(8) {
        if short(record, 0)? == usize::from(ATTACH_DATA) && short(record, 2)? == usize::from(OBJECT_TYPE) {
            return Ok(integer(allocation(integer(record, 4, 4)?)?, 0, 4)? as u32);
        }
    }
    Err(damaged())
}

/// A read-only file in which one page is replaced.
pub struct View {
    file: File,
    page_at: u64,
    page: Vec<u8>,
    position: u64,
}

impl Read for View {
    fn read(&mut self, buffer: &mut [u8]) -> io::Result<usize> {
        self.file.seek(SeekFrom::Start(self.position))?;
        let count = self.file.read(buffer)?;
        for (at, byte) in (self.position..).zip(&mut buffer[..count]) {
            if let Some(index) = at.checked_sub(self.page_at) {
                if let Some(replaced) = usize::try_from(index).ok().and_then(|index| self.page.get(index)) {
                    *byte = *replaced;
                }
            }
        }
        self.position += count as u64;
        Ok(count)
    }
}

impl Seek for View {
    fn seek(&mut self, target: SeekFrom) -> io::Result<u64> {
        if let SeekFrom::Current(offset) = target {
            self.position = self.position.checked_add_signed(offset).ok_or_else(damaged)?;
        } else {
            self.position = self.file.seek(target)?;
        }
        Ok(self.position)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn empty_pst() -> PathBuf {
        Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/data/Empty.pst")
    }

    #[test]
    fn finds_nodes_and_gives_a_view() {
        let archive = Archive::new(&empty_pst(), true).unwrap();
        // The message store node, and a node that does not exist.
        let store = archive.node(0x21).unwrap();
        assert_eq!(store, Node { data: 0x108, subnodes: 0 });
        assert!(archive.node(0x20_0004).is_err());

        let replaced = Node { data: 0x1234, subnodes: 0x5678 };
        let mut seen = Vec::new();
        archive.view(0x21, replaced).unwrap().read_to_end(&mut seen).unwrap();
        let original = std::fs::read(empty_pst()).unwrap();
        assert_eq!(seen.len(), original.len());
        let changed: Vec<usize> = (0..seen.len()).filter(|at| seen[*at] != original[*at]).collect();
        let page = changed[0] / PAGE_BYTES * PAGE_BYTES;
        assert!(changed.iter().all(|at| (page..page + PAGE_BYTES).contains(at)));
        assert_eq!(checksum(&seen[page..page + 496]).to_le_bytes(), seen[page + 500..page + 504]);
        assert_eq!(checksum(&original[page..page + 496]).to_le_bytes(), original[page + 500..page + 504]);
    }

    #[test]
    fn a_damaged_heap_is_an_error() {
        for heap in [&b""[..], &[0; 64], &[0xFF; 64], &[12, 0, 0xEC, 0xBC, 0x20, 0, 0, 0, 0, 0, 0, 0, 1, 0, 0, 0, 0xFF, 0xFF, 0, 0]] {
            assert!(attached_message(heap).is_err());
        }
    }
}
