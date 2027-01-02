//! Compatibilidade com str.lower do bot em CPython 3.12 (Unicode 15).
//! As tabelas do Rust 1.99 são Unicode 17. Um alias a mais pode limpar a fila.

/// Letras com conversão para minúsculas introduzida em Unicode 16 ou 17.
fn new_capital(c: char) -> bool {
    matches!(c as u32,
        0x1c89 | 0xa7cb | 0xa7cc | 0xa7ce | 0xa7d2 | 0xa7d4 | 0xa7da | 0xa7dc |
        0x10d50..=0x10d65 | 0x16ea0..=0x16eb8)
}

/// Diferenças de Cased e Case_Ignorable no contexto de Final_Sigma.
/// Substitutos de um escalar preservam a posição do sigma no texto convertido.
fn context(c: char) -> char {
    match c as u32 {
        0x295 => 'a',
        0x1171e => '.',
        0x130 => 'i', // A única expansão incondicional de lower é İ → i + U+0307.
        0x897
        | 0x1acf..=0x1add
        | 0x1ae0..=0x1aeb
        | 0x1c89..=0x1c8a
        | 0xa7cb..=0xa7cf
        | 0xa7d2
        | 0xa7d4
        | 0xa7da..=0xa7dc
        | 0xa7f1
        | 0x10d4e
        | 0x10d50..=0x10d65
        | 0x10d69..=0x10d6d
        | 0x10d6f..=0x10d85
        | 0x10ec5
        | 0x10efa..=0x10efc
        | 0x113bb..=0x113c0
        | 0x113ce
        | 0x113d0
        | 0x113d2
        | 0x113e1..=0x113e2
        | 0x11b60
        | 0x11b62..=0x11b64
        | 0x11b66
        | 0x11dd9
        | 0x11f5a
        | 0x1611e..=0x16129
        | 0x1612d..=0x1612f
        | 0x16d40..=0x16d42
        | 0x16d6b..=0x16d6c
        | 0x16ea0..=0x16eb8
        | 0x16ebb..=0x16ed3
        | 0x16ff2..=0x16ff3
        | 0x1e5ee..=0x1e5ef
        | 0x1e6e3
        | 0x1e6e6
        | 0x1e6ee..=0x1e6ef
        | 0x1e6f5
        | 0x1e6ff => ' ',
        _ => c,
    }
}

/// Compara prefixo e alias como a referência, sem normalização nem casefold.
pub fn python_lowercase(text: &str) -> String {
    if text.is_ascii() {
        return text.to_ascii_lowercase();
    }
    if !text.contains('Σ') && !text.chars().any(new_capital) {
        return text.to_lowercase();
    }
    let mut out = String::with_capacity(text.len());
    let contextual = text
        .contains('Σ')
        .then(|| text.chars().map(context).collect::<String>().to_lowercase());
    let mut positions = contextual.as_deref().unwrap_or_default().chars();
    for c in text.chars() {
        let mapped = positions.next();
        if c == 'Σ' {
            out.push(mapped.expect("um escalar por posição"));
        } else if new_capital(c) {
            out.push(c);
        } else {
            out.extend(c.to_lowercase());
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn prefix_and_whole_alias_have_distinct_contexts() {
        for (text, expected) in [
            ("ΟΣ", "ος"),
            ("ΟΣping", "οσping"),
            ("İΣ", "i\u{307}ς"),
            ("\u{a7cb}Σ", "\u{a7cb}σ"),
            ("AΣ\u{1c8a}", "aς\u{1c8a}"),
            ("A\u{897}Σ", "a\u{897}σ"),
            ("\u{295}Σ", "\u{295}ς"),
            ("A\u{1171e}Σ", "a\u{1171e}ς"),
            ("\u{264}Σ", "\u{264}ς"),
        ] {
            assert_eq!(python_lowercase(text), expected);
        }
    }

    #[test]
    fn new_letters_remain_distinct() {
        let mut count = 0;
        for c in (char::MIN..=char::MAX).filter(|&c| new_capital(c)) {
            assert_eq!(python_lowercase(&format!("{c}CLEAR")), format!("{c}clear"));
            assert_eq!(context(c), ' ');
            count += 1;
        }
        assert_eq!(count, 55);
    }
}
