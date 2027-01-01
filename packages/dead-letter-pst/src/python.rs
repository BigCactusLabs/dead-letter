//! The Python functions: plain `dict`, `list`, `str`, `bytes`, `int`, `bool` and `None` only.

use std::path::PathBuf;

use pyo3::{
    exceptions::PyValueError,
    prelude::*,
    types::{PyBytes, PyDict, PyList},
};

use crate::{extract, inspect, Attachment, Field, Fields, Limits, Message, PstError, Text};

impl From<PstError> for PyErr {
    /// A `ValueError` whose only argument is the error code.
    fn from(error: PstError) -> Self {
        PyValueError::new_err(error.code())
    }
}

fn fields_dict<'py>(py: Python<'py>, fields: &Fields) -> PyResult<Bound<'py, PyDict>> {
    let dict = PyDict::new(py);
    for (name, value) in fields {
        match value {
            Field::Text(Text::Unicode(text)) => dict.set_item(name, text)?,
            Field::Text(Text::Bytes(bytes)) | Field::Binary(bytes) => {
                dict.set_item(name, PyBytes::new(py, bytes))?
            }
            Field::Int(number) => dict.set_item(name, number)?,
            Field::Bool(flag) => dict.set_item(name, flag)?,
        }
    }
    Ok(dict)
}

fn attachment_dict<'py>(py: Python<'py>, attachment: &Attachment) -> PyResult<Bound<'py, PyDict>> {
    let dict = fields_dict(py, &attachment.fields)?;
    dict.set_item("method", attachment.method)?;
    dict.set_item("data", attachment.data.as_ref().map(|data| PyBytes::new(py, data)))?;
    dict.set_item(
        "embedded",
        attachment.embedded.as_ref().map(|inner| message_dict(py, inner)).transpose()?,
    )?;
    Ok(dict)
}

fn message_dict<'py>(py: Python<'py>, message: &Message) -> PyResult<Bound<'py, PyDict>> {
    let dict = fields_dict(py, &message.fields)?;
    let recipients = PyList::empty(py);
    for recipient in &message.recipients {
        recipients.append(fields_dict(py, recipient)?)?;
    }
    dict.set_item("recipients", recipients)?;
    let attachments = PyList::empty(py);
    for attachment in &message.attachments {
        attachments.append(attachment_dict(py, attachment)?)?;
    }
    dict.set_item("attachments", attachments)?;
    dict.set_item("embedded_limit_exceeded", message.embedded_limit_exceeded)?;
    dict.set_item("budget_exceeded", message.budget_exceeded)?;
    dict.set_item("unreadable_parts", message.unreadable_parts)?;
    Ok(dict)
}

/// List the folders and items of an archive, without opening any item.
///
/// `message_class` is empty when the list has none for an item, and None when it
/// cannot be read.
#[pyfunction]
fn inspect_pst(
    py: Python<'_>,
    path: PathBuf,
    max_folders: usize,
    max_items: usize,
) -> PyResult<Py<PyAny>> {
    let found = inspect(&path, max_folders, max_items)?;
    let dict = PyDict::new(py);
    dict.set_item("format", found.format.name())?;
    dict.set_item("store_name", &found.store_name)?;
    let folders = PyList::empty(py);
    let mut paths = Vec::with_capacity(found.folders.len());
    for folder in &found.folders {
        let entry = PyDict::new(py);
        // One list object for a folder and all its items.
        let path = PyList::new(py, &folder.path)?;
        entry.set_item("node_id", folder.node_id)?;
        entry.set_item("parent_node_id", folder.parent)?;
        entry.set_item("path", &path)?;
        entry.set_item("content_count", folder.content_count)?;
        folders.append(entry)?;
        paths.push(path);
    }
    dict.set_item("folders", folders)?;
    let items = PyList::empty(py);
    for item in &found.items {
        let entry = PyDict::new(py);
        entry.set_item("node_id", item.node_id)?;
        entry.set_item("folder", &paths[item.folder])?;
        entry.set_item("folder_node_id", found.folders[item.folder].node_id)?;
        entry.set_item("message_class", &item.message_class)?;
        entry.set_item("subject", &item.subject)?;
        entry.set_item("size", item.size)?;
        items.append(entry)?;
    }
    dict.set_item("items", items)?;
    dict.set_item("truncated", found.truncated)?;
    dict.set_item("unreadable_folders", found.unreadable_folders)?;
    Ok(dict.into_any().unbind())
}

/// Read one message with its recipients and attachments.
///
/// Only an attachment stored by value has `data`. Linked files and OLE objects
/// are listed by name and never opened.
#[pyfunction]
fn extract_message(
    py: Python<'_>,
    path: PathBuf,
    node_id: u32,
    max_bytes: usize,
    max_parts: usize,
    max_depth: usize,
    max_embedded: usize,
) -> PyResult<Py<PyAny>> {
    let message = extract(&path, node_id, Limits { max_bytes, max_parts, max_depth, max_embedded })?;
    Ok(message_dict(py, &message)?.into_any().unbind())
}

#[pymodule]
fn dead_letter_pst(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add("__version__", env!("CARGO_PKG_VERSION"))?;
    module.add_function(wrap_pyfunction!(inspect_pst, module)?)?;
    module.add_function(wrap_pyfunction!(extract_message, module)?)?;
    Ok(())
}
