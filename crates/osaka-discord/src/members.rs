//! Resolução local da prova de membro para o atalho compartilhado `_p`.

use crate::{Authorization, Evidence, Refusal};

/// Identidade e nomes atuais de um só membro, inclusive apelidos.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Member<'a> {
    pub id: u64,
    pub names: &'a [&'a str],
}

/// Um ID ou uma menção exige prova, mesmo se a consulta não encontrou ninguém.
fn explicit_id(argument: &str) -> Result<Option<u64>, Refusal> {
    let digits = if let Some(mention) = argument.strip_prefix("<@") {
        let mention = mention.strip_suffix('>').ok_or(Refusal::InvalidTarget)?;
        mention.strip_prefix('!').unwrap_or(mention)
    } else if argument.bytes().all(|b| b.is_ascii_digit()) {
        argument
    } else {
        return Ok(None);
    };
    if !digits.bytes().all(|b| b.is_ascii_digit()) {
        return Err(Refusal::InvalidTarget);
    }
    let id = digits.parse::<u64>().map_err(|_| Refusal::InvalidTarget)?;
    if id == 0 {
        return Err(Refusal::InvalidTarget);
    }
    Ok(Some(id))
}

impl Authorization<'_> {
    /// Somente Ok(None) deixa o argumento seguir como busca.
    pub(super) fn panel_target(&self, argument: &str) -> Result<Option<u64>, Refusal> {
        let id = explicit_id(argument)?;
        let Evidence::Members {
            guild_id,
            query,
            members,
        } = self.evidence
        else {
            return if id.is_some() {
                Err(Refusal::InvalidTarget)
            } else {
                Ok(None)
            };
        };
        if guild_id != self.identity.guild_id || query != argument {
            return Err(Refusal::InvalidTarget);
        }
        if let Some(id) = id {
            return members
                .iter()
                .any(|m| m.id == id)
                .then_some(Some(id))
                .ok_or(Refusal::InvalidTarget);
        }

        let name = crate::python_lowercase(argument);
        let unwrapped = name.trim_start_matches('<');
        if unwrapped.starts_with("https://") || unwrapped.starts_with("http://") {
            return Ok(None);
        }
        let mut exact = members.iter().filter(|member| {
            member
                .names
                .iter()
                .any(|alias| crate::python_lowercase(alias.trim()) == name)
        });
        let Some(first) = exact.next() else {
            return Ok(None);
        };
        if first.id == 0 {
            return Err(Refusal::InvalidTarget);
        }
        if exact.any(|m| m.id != first.id) {
            return Err(Refusal::AmbiguousTarget);
        }
        Ok(Some(first.id))
    }
}
