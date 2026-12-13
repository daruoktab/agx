//! CPU-intensive scans for AGX's incremental responses. Python owns JSON decoding.
use pyo3::prelude::*;

#[pyclass]
#[derive(Default)]
struct FrameScanner {
    pending: String,
    depth: usize,
    quoted: bool,
    escaped: bool,
    #[pyo3(get)]
    done: bool,
}

#[pymethods]
impl FrameScanner {
    #[new]
    fn new() -> Self {
        Self::default()
    }

    // Called after the XSSI header and optional outer '[' have been consumed.
    // Only ASCII structural bytes are slice boundaries, even for UTF-8 content.
    fn push(&mut self, chunk: &str) -> Vec<String> {
        let mut frames = Vec::new();
        if self.done {
            return frames;
        }
        let mut start = 0;
        for (i, byte) in chunk.bytes().enumerate() {
            if self.depth == 0 {
                match byte {
                    b'{' => {
                        start = i;
                        self.depth = 1;
                    }
                    b']' => {
                        self.done = true;
                        break;
                    }
                    _ => {}
                }
            } else if self.quoted {
                if self.escaped {
                    self.escaped = false;
                } else if byte == b'\\' {
                    self.escaped = true;
                } else if byte == b'"' {
                    self.quoted = false;
                }
            } else {
                match byte {
                    b'"' => self.quoted = true,
                    b'{' | b'[' => self.depth += 1,
                    b'}' | b']' => {
                        self.depth -= 1;
                        if self.depth == 0 {
                            self.pending.push_str(&chunk[start..=i]);
                            frames.push(std::mem::take(&mut self.pending));
                        }
                    }
                    _ => {}
                }
            }
        }
        if self.depth > 0 {
            self.pending.push_str(&chunk[start..]);
        }
        frames
    }
}

#[pyfunction]
fn common_prefix_len(a: &str, b: &str) -> usize {
    a.chars().zip(b.chars()).take_while(|(x, y)| x == y).count()
}

// Keep the order and weights of _TOKEN_SCAN_RE in agx_cli.py.
#[pyfunction]
fn estimate_gemini_tokens(text: &str) -> usize {
    if text.is_empty() {
        return 0;
    }
    let mut chars = text.chars().peekable();
    let mut total: f64 = 0.0;
    while let Some(ch) = chars.next() {
        total += match ch {
            'a'..='z' | 'A'..='Z' => {
                let mut n = 1usize;
                while chars.next_if(char::is_ascii_alphabetic).is_some() {
                    n += 1;
                }
                1.0 + n.saturating_sub(4) as f64 / 4.2
            }
            '0'..='9' => {
                let mut n = 1usize;
                while chars.next_if(char::is_ascii_digit).is_some() {
                    n += 1;
                }
                n.div_ceil(3) as f64
            }
            '\n' => 0.5,
            '\u{3040}'..='\u{30ff}'
            | '\u{3400}'..='\u{4dbf}'
            | '\u{4e00}'..='\u{9fff}'
            | '\u{f900}'..='\u{faff}'
            | '\u{ac00}'..='\u{d7af}' => 0.68,
            '_' | '\u{1c}'..='\u{1f}' => continue,
            c if c.is_whitespace() || c.is_alphanumeric() => continue,
            c if c >= '\u{3040}' => 0.68,
            _ => 0.65,
        }
    }
    (total.round_ties_even() as usize).max(1)
}

#[pymodule]
fn agx_native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<FrameScanner>()?;
    m.add_function(wrap_pyfunction!(common_prefix_len, m)?)?;
    m.add_function(wrap_pyfunction!(estimate_gemini_tokens, m)?)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn stream_handles_escapes_and_nested_arrays_across_chunks() {
        let mut scanner = FrameScanner::new();
        let frame = r#"{"x":["文字🙂\"}]",{"a":"\\"}]}"#;
        let stream = format!("{frame}, {{}}] {{}}");
        let frames: Vec<_> = stream
            .chars()
            .flat_map(|c| scanner.push(&c.to_string()))
            .collect();
        assert_eq!(frames, [frame, "{}"]);
        assert!(scanner.done);
    }

    #[test]
    fn counts_characters_and_rounds_half_to_even() {
        assert_eq!(common_prefix_len("a🌱é", "a🌱ê"), 2);
        assert_eq!(estimate_gemini_tokens(""), 0);
        assert_eq!(estimate_gemini_tokens("123456\n "), 2);
        assert_eq!(estimate_gemini_tokens("hello 世界 🙂"), 3);
    }
}
