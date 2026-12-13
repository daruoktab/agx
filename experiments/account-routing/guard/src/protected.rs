//! Windows current-user DPAPI. Only the explicit unprotect API exports plaintext.
use super::{profile, read_bounded, MAX_STATE};
use pyo3::{exceptions::PyRuntimeError, prelude::*, types::PyBytes};
use sha2::{Digest, Sha256};
use std::ptr::{null, null_mut};
use windows_sys::Win32::{
    Foundation::LocalFree,
    Security::Cryptography::{
        CryptProtectData, CryptUnprotectData, CRYPTPROTECT_UI_FORBIDDEN, CRYPT_INTEGER_BLOB,
    },
};
use zeroize::Zeroize;

const MAX_DATA: usize = 16 * 1024 * 1024;
const OVERHEAD: usize = 4096;
const MAGIC: &[u8] = b"AGX\x01";
const HEADER: usize = MAGIC.len() + 32;

struct Output(CRYPT_INTEGER_BLOB);

impl Output {
    fn bytes(&self) -> &[u8] {
        if self.0.pbData.is_null() {
            return &[];
        }
        // SAFETY: DPAPI allocated cbData readable bytes, owned until Drop.
        unsafe { std::slice::from_raw_parts(self.0.pbData, self.0.cbData as usize) }
    }
}

impl Drop for Output {
    fn drop(&mut self) {
        if !self.0.pbData.is_null() {
            // SAFETY: this is the sole owner of the DPAPI LocalAlloc buffer.
            unsafe {
                std::slice::from_raw_parts_mut(self.0.pbData, self.0.cbData as usize).zeroize();
                LocalFree(self.0.pbData.cast());
            }
        }
    }
}

fn input(bytes: &[u8]) -> CRYPT_INTEGER_BLOB {
    CRYPT_INTEGER_BLOB {
        cbData: bytes.len() as u32,
        pbData: bytes.as_ptr().cast_mut(),
    }
}

fn dpapi(data: &[u8], purpose: &str, encrypt: bool) -> Option<Output> {
    if purpose.trim().is_empty()
        || purpose.len() > 256
        || data.len()
            > if encrypt {
                MAX_DATA
            } else {
                MAX_DATA + OVERHEAD
            }
    {
        return None;
    }
    let entropy = Sha256::new()
        .chain_update(b"agx/account-routing/v1\0")
        .chain_update(purpose.as_bytes())
        .finalize();
    let mut out = Output(CRYPT_INTEGER_BLOB::default());
    // SAFETY: input and entropy are read-only for each synchronous call.
    // No prompt, description, or machine-scope flag is supplied.
    let ok = unsafe {
        if encrypt {
            CryptProtectData(
                &input(data),
                null(),
                &input(&entropy),
                null(),
                null(),
                CRYPTPROTECT_UI_FORBIDDEN,
                &mut out.0,
            )
        } else {
            CryptUnprotectData(
                &input(data),
                null_mut(),
                &input(&entropy),
                null(),
                null(),
                CRYPTPROTECT_UI_FORBIDDEN,
                &mut out.0,
            )
        }
    };
    if ok == 0
        || out.0.pbData.is_null()
        || out.bytes().len()
            > if encrypt {
                MAX_DATA + OVERHEAD
            } else {
                MAX_DATA
            }
    {
        return None;
    }
    Some(out)
}

fn failure() -> PyErr {
    PyRuntimeError::new_err("Profile protection failed.")
}

// DPAPI can ignore trailing bytes. Check the complete file for corruption
// before calling DPAPI, which provides the actual cryptographic integrity.
fn open_blob(blob: &[u8], purpose: &str) -> Option<Output> {
    if blob.len() > MAX_DATA + OVERHEAD + HEADER {
        return None;
    }
    let (checksum, body) = blob.strip_prefix(MAGIC)?.split_at_checked(32)?;
    if checksum != &Sha256::digest(body)[..] {
        return None;
    }
    dpapi(body, purpose, false)
}

#[pyfunction]
fn protect<'py>(py: Python<'py>, data: &[u8], purpose: &str) -> PyResult<Bound<'py, PyBytes>> {
    let out = dpapi(data, purpose, true).ok_or_else(failure)?;
    let body = out.bytes();
    PyBytes::new_with(py, HEADER + body.len(), |buf| {
        buf[..MAGIC.len()].copy_from_slice(MAGIC);
        buf[MAGIC.len()..HEADER].copy_from_slice(&Sha256::digest(body));
        buf[HEADER..].copy_from_slice(body);
        Ok(())
    })
}

#[pyfunction]
fn seal_profile_file<'py>(
    py: Python<'py>,
    file_path: &str,
    purpose: &str,
) -> PyResult<Bound<'py, PyBytes>> {
    let name = match purpose {
        "cookie" => "cookie.txt",
        "state" => "session_state.json",
        _ => return Err(failure()),
    };
    if std::path::Path::new(file_path).file_name() != Some(std::ffi::OsStr::new(name)) {
        return Err(failure());
    }
    let data = read_bounded(file_path, MAX_STATE).ok_or_else(failure)?;
    if data.is_empty() || (purpose == "state" && profile(&data).is_none()) {
        return Err(failure());
    }
    protect(py, &data, purpose)
}

#[pyfunction]
fn unprotect<'py>(py: Python<'py>, blob: &[u8], purpose: &str) -> PyResult<Bound<'py, PyBytes>> {
    let out = open_blob(blob, purpose).ok_or_else(failure)?;
    Ok(PyBytes::new(py, out.bytes()))
}

#[pyfunction]
fn read_protected_profile(file_path: &str) -> Option<(String, String, String)> {
    let blob = read_bounded(file_path, MAX_STATE + OVERHEAD + HEADER)?;
    let state = open_blob(&blob, "state")?;
    if state.bytes().len() > MAX_STATE {
        return None;
    }
    profile(state.bytes())
}

pub(super) fn register(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(seal_profile_file, module)?)?;
    module.add_function(wrap_pyfunction!(protect, module)?)?;
    module.add_function(wrap_pyfunction!(unprotect, module)?)?;
    module.add_function(wrap_pyfunction!(read_protected_profile, module)?)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn roundtrip_and_rejection() {
        let dummy = b"fixture-only\0sample";
        let sealed = dpapi(dummy, "state", true).unwrap();
        assert!(sealed.bytes() != dummy);
        assert!(dpapi(sealed.bytes(), "state", false).unwrap().bytes() == dummy);
        assert!(dpapi(sealed.bytes(), "cookie", false).is_none());
        let mut blob = [MAGIC, &Sha256::digest(sealed.bytes())[..], sealed.bytes()].concat();
        assert!(open_blob(&blob, "state").unwrap().bytes() == dummy);
        blob.push(0);
        assert!(open_blob(&blob, "state").is_none());
        let mut modified = sealed.bytes().to_vec();
        *modified.last_mut().unwrap() ^= 1;
        assert!(dpapi(&modified, "state", false).is_none());
        assert!(dpapi(dummy, "state", false).is_none());
        assert!(dpapi(dummy, "", true).is_none());
    }
}
