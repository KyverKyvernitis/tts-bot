use crate::Error;
use serde::{Deserialize, Deserializer, Serialize, Serializer};
use std::{fmt, num::NonZeroU64, str::FromStr};

/// O painel transmite texto decimal e há interfaces legadas que usam inteiros.
/// O formato acompanha o valor na saída, mas não muda a identidade no cache.
#[derive(Clone, Copy, Debug)]
pub struct GuildId {
    value: NonZeroU64,
    as_text: bool,
}

impl GuildId {
    pub fn get(self) -> u64 {
        self.value.get()
    }

    pub fn to_bson_long(self) -> Result<i64, Error> {
        i64::try_from(self.get()).map_err(|_| Error::InvalidGuildId)
    }
}

impl PartialEq for GuildId {
    fn eq(&self, other: &Self) -> bool {
        self.value == other.value
    }
}

impl Eq for GuildId {}

impl fmt::Display for GuildId {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        self.value.fmt(f)
    }
}

impl FromStr for GuildId {
    type Err = Error;

    fn from_str(text: &str) -> Result<Self, Error> {
        if text.starts_with('0') || !text.bytes().all(|b| b.is_ascii_digit()) {
            return Err(Error::InvalidGuildId);
        }
        Ok(Self {
            value: text.parse().map_err(|_| Error::InvalidGuildId)?,
            as_text: true,
        })
    }
}

impl Serialize for GuildId {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        if self.as_text {
            serializer.collect_str(self)
        } else {
            serializer.serialize_u64(self.get())
        }
    }
}

impl<'de> Deserialize<'de> for GuildId {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        #[derive(Deserialize)]
        #[serde(untagged)]
        enum Id {
            Text(String),
            Integer(NonZeroU64),
        }

        match Id::deserialize(deserializer)? {
            Id::Text(text) => text.parse().map_err(serde::de::Error::custom),
            Id::Integer(value) => Ok(Self {
                value,
                as_text: false,
            }),
        }
    }
}
