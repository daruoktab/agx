use pyo3::prelude::*;
use serde::Deserialize;
use sha2::{Digest, Sha256};
use std::{fs, io::Read, path::Path};
use zeroize::Zeroizing;

#[cfg(windows)]
mod protected;

#[pyfunction]
fn email_id(email: &str) -> Option<String> {
    let email = email.trim_ascii();
    let (user, domain) = email.split_once('@')?;
    if email.len() > 254
        || user.is_empty()
        || user.len() > 64
        || user.starts_with('.')
        || user.ends_with('.')
        || user.contains("..")
        || !user
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"_+.-".contains(&b))
        || !domain.contains('.')
        || domain.split('.').any(|label| {
            label.is_empty()
                || label.len() > 63
                || label.starts_with('-')
                || label.ends_with('-')
                || !label
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b == b'-')
        })
    {
        return None;
    }
    let normalized = Zeroizing::new(email.to_ascii_lowercase());
    Some(format!("{:x}", Sha256::digest(normalized.as_bytes())))
}

#[pyfunction]
fn parse_host(output: &[u8]) -> Option<String> {
    if output.len() > 16384 || !output.is_ascii() {
        return None;
    }
    let mut clean = Zeroizing::new(String::with_capacity(output.len()));
    let mut bytes = output.iter().copied().peekable();
    while let Some(b) = bytes.next() {
        if b == 27 {
            if bytes.next()? != b'[' {
                return None;
            }
            while bytes
                .next_if(|c| c.is_ascii_digit() || *c == b';')
                .is_some()
            {}
            if bytes.next()? != b'm' {
                return None;
            }
        } else {
            clean.push(b as char);
        }
    }
    let mut words = clean.split_ascii_whitespace();
    for word in ["Signed", "in", "as"] {
        if words.next()? != word {
            return None;
        }
    }
    let email = words.next()?;
    if !words.eq(["(Google", "OAuth)."]) {
        return None;
    }
    email_id(email)
}

// Borrow fields from the wiped input. Unknown fields (including tokens) are skipped.
#[derive(Deserialize)]
struct Profile<'a> {
    email: &'a str,
    gaia_id: Option<&'a str>,
    authuser: &'a str,
    logged_in: bool,
    synced_at: &'a str,
}

fn profile(data: &[u8]) -> Option<(String, String, String)> {
    if data.trim_ascii_start().first() != Some(&b'{') {
        return None;
    }
    let p: Profile = serde_json::from_slice(data).ok()?;
    if !p.logged_in
        || p.synced_at.trim().is_empty()
        || p.authuser.is_empty()
        || !p.authuser.bytes().all(|b| b.is_ascii_digit())
    {
        return None;
    }
    let gaia = match p.gaia_id {
        None | Some("") => String::new(),
        Some(id) => format!("{:x}", Sha256::digest(id.as_bytes())),
    };
    Some((email_id(p.email)?, gaia, p.authuser.to_owned()))
}

const MAX_STATE: usize = 1024 * 1024;

fn read_bounded(path: &str, max: usize) -> Option<Zeroizing<Vec<u8>>> {
    let path = Path::new(path);
    let mut options = fs::File::options();
    options.read(true);
    #[cfg(windows)]
    {
        use std::os::windows::fs::OpenOptionsExt;
        use windows_sys::Win32::Storage::FileSystem::FILE_FLAG_OPEN_REPARSE_POINT;
        options.custom_flags(FILE_FLAG_OPEN_REPARSE_POINT);
    }
    #[cfg(not(windows))]
    if !path.symlink_metadata().ok()?.is_file() {
        return None;
    }
    let file = options.open(path).ok()?;
    let meta = file.metadata().ok()?;
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        use windows_sys::Win32::Storage::FileSystem::FILE_ATTRIBUTE_REPARSE_POINT;
        if meta.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT != 0 {
            return None;
        }
    }
    if !meta.is_file() || meta.len() > max as u64 {
        return None;
    }
    // Read one extra byte to detect growth without reallocating sensitive data.
    let mut buf = Zeroizing::new(Vec::with_capacity(meta.len() as usize + 1));
    file.take(meta.len() + 1).read_to_end(&mut buf).ok()?;
    if buf.len() as u64 != meta.len() {
        return None;
    }
    Some(buf)
}

#[pyfunction]
fn read_profile(path: &str) -> Option<(String, String, String)> {
    profile(&read_bounded(path, MAX_STATE)?)
}

#[pyfunction]
fn reject_secrets(text: &str) -> bool {
    let lower = Zeroizing::new(text.to_ascii_lowercase());
    let trim = |c: char| c.is_ascii_whitespace() || matches!(c, '\\' | '"' | '\'');
    for (i, _) in lower.match_indices([':', '=']) {
        let key = lower[..i]
            .trim_end_matches(trim)
            .rsplit(|c: char| !c.is_ascii_alphanumeric() && !matches!(c, '-' | '_'))
            .next()
            .unwrap_or("");
        if matches!(
            key,
            "authorization"
                | "proxy-authorization"
                | "cookie"
                | "set-cookie"
                | "sid"
                | "hsid"
                | "ssid"
                | "apisid"
                | "sapisid"
                | "sidcc"
                | "osid"
                | "xsrf"
                | "graphql_xsrf"
                | "worker_token"
                | "server_token"
                | "snlm0e"
                | "x-framework-xsrf-token"
                | "xsrftoken"
                | "xsrf-token"
                | "xsrf_token"
                | "x-xsrf-token"
                | "csrf_token"
                | "x-csrf-token"
                | "api_key"
                | "apikey"
                | "api-key"
                | "x-api-key"
                | "x-goog-api-key"
                | "access_token"
                | "refresh_token"
                | "gemini_cookie"
                | "gemini_api_key"
                | "google_api_key"
                | "session"
                | "sessionid"
                | "session_id"
        ) || key.starts_with("__secure-")
            || key.starts_with("__host-")
        {
            let value = lower[i + 1..].trim_start_matches(trim);
            if !value.is_empty() && !value.starts_with([',', '}', ']', ';']) {
                return true;
            }
        }
    }
    let mut words = lower.split_ascii_whitespace();
    while let Some(word) = words.next() {
        if matches!(
            word.trim_matches(trim),
            "bearer" | "sapisidhash" | "-b" | "--cookie"
        ) && words.next().is_some()
        {
            return true;
        }
    }
    lower.contains("--cookie=")
        || text.split("AIza").skip(1).any(|s| {
            s.bytes()
                .take_while(|b| b.is_ascii_alphanumeric() || b"_-".contains(b))
                .take(35)
                .count()
                == 35
        })
}

#[cfg(test)]
mod tests {
    use super::*;
    const STATE: &str = r#"{"email":"River@example.invalid","logged_in":true,"synced_at":"fixture","gaia_id":"fake-id","authuser":"12","graphql_xsrf":"unused"}"#;

    #[test]
    fn host_matches_profile() {
        let id = email_id(" river@example.invalid ").unwrap();
        let status = b"\r\nSigned in as \x1b[32mRIVER@example.invalid\x1b[0m (Google OAuth).\n";
        assert_eq!(parse_host(status), Some(id.clone()));
        assert_eq!(
            profile(STATE.as_bytes()),
            Some((id, format!("{:x}", Sha256::digest(b"fake-id")), "12".into()))
        );
        assert_eq!(
            profile(STATE.replace("fake-id", "").as_bytes()).unwrap().1,
            ""
        );
    }

    #[test]
    fn ambiguous_or_incomplete() {
        for address in [
            "r***@example.invalid",
            "r...@example.invalid",
            "@example.invalid",
            "x@@example.invalid",
            "x@.invalid",
            "x@localhost",
            "rïver@example.invalid",
        ] {
            assert!(email_id(address).is_none());
        }
        let status = b"Signed in as river@example.invalid (Google OAuth).";
        assert!(parse_host(&status.repeat(2)).is_none());
        assert!(parse_host(b"Signed out.").is_none());
        assert!(parse_host(b"\x1b[2J").is_none());
        assert!(parse_host(&[b' '; 16385]).is_none());
    }

    #[test]
    fn invalid_state() {
        for (old, new) in [
            ("true", "false"),
            ("true", "1"),
            ("fixture", " "),
            ("12", ""),
            ("12", "١"),
            ("12", "1.2"),
            ("River", "***"),
            ("fake-id\"", "fake-id\",\"gaia_id\":\"second\""),
        ] {
            assert!(profile(STATE.replace(old, new).as_bytes()).is_none());
        }
        assert!(profile(b"{}").is_none());
        assert!(profile(b"[").is_none());
        assert!(read_profile("missing-fixture/session_state.json").is_none());
        assert!(read_profile(".").is_none());
    }

    #[test]
    fn secret_patterns() {
        for sample in [
            r#"{"graphql_xsrf":"fake"}"#,
            r#"{\"api_key\":\"fake\"}"#,
            "Cookie: sample=fake",
            "SID=fake",
            "__Secure-1PSID=fake",
            "Authorization: Basic fake",
            "curl -H 'X-Goog-Api-Key: fake'",
            "curl -b 'sample=fake'",
            "Bearer fake",
        ] {
            assert!(reject_secrets(sample));
        }
        for sample in [
            r#"{"name":"agx_mcp_model","models":["gemini-3-pro"]}"#,
            "Use an API key or cookie",
            r#"{"api_key":""}"#,
        ] {
            assert!(!reject_secrets(sample));
        }
    }
}

#[pymodule]
fn agx_guard(module: &Bound<'_, PyModule>) -> PyResult<()> {
    #[cfg(windows)]
    protected::register(module)?;
    module.add_function(wrap_pyfunction!(email_id, module)?)?;
    module.add_function(wrap_pyfunction!(parse_host, module)?)?;
    module.add_function(wrap_pyfunction!(read_profile, module)?)?;
    module.add_function(wrap_pyfunction!(reject_secrets, module)?)?;
    Ok(())
}
