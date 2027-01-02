//! Forma fechada do HelpCenterView da bancada v1. O texto vem da cog.
//! Nenhuma URL, ação, mídia, emoji remoto ou destino é escolhido livremente.
use super::{HelpSource, LegacyError};
use serde::{
    de::{value::MapAccessDeserializer, MapAccess, Visitor},
    Deserialize, Deserializer, Serialize,
};
use std::{fmt, marker::PhantomData};

// Serde aceita sequências posicionais para structs. Obrigar mapa em cada
// nó também preserva a detecção de chaves repetidas antes da validação.
#[derive(Debug, Serialize)]
#[serde(transparent)]
struct Object<T>(T);

impl<'de, T: Deserialize<'de>> Deserialize<'de> for Object<T> {
    fn deserialize<D: Deserializer<'de>>(input: D) -> Result<Self, D::Error> {
        struct MapOnly<T>(PhantomData<T>);
        impl<'de, T: Deserialize<'de>> Visitor<'de> for MapOnly<T> {
            type Value = Object<T>;
            fn expecting(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
                f.write_str("objeto de Components V2")
            }
            fn visit_map<M: MapAccess<'de>>(self, map: M) -> Result<Self::Value, M::Error> {
                T::deserialize(MapAccessDeserializer::new(map)).map(Object)
            }
        }
        input.deserialize_map(MapOnly(PhantomData))
    }
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(untagged)]
enum Accent {
    Color(u32),
    None(()),
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Container {
    r#type: u8,
    accent_color: Accent,
    spoiler: bool,
    components: Vec<Object<Block>>,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(untagged, deny_unknown_fields)]
enum Block {
    Text {
        r#type: u8,
        content: String,
    },
    Separator {
        r#type: u8,
        divider: bool,
        spacing: u8,
    },
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Row<T> {
    r#type: u8,
    components: T,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Select {
    r#type: u8,
    custom_id: String,
    min_values: u8,
    max_values: u8,
    disabled: bool,
    required: bool,
    placeholder: String,
    options: [Object<Choice>; 3],
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Choice {
    label: String,
    value: String,
    default: bool,
    description: String,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Emoji {
    id: (),
    name: String,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(untagged, deny_unknown_fields)]
enum Button {
    Close {
        r#type: u8,
        style: u8,
        disabled: bool,
        custom_id: String,
        emoji: Object<Emoji>,
    },
    Home {
        r#type: u8,
        style: u8,
        disabled: bool,
        label: String,
        custom_id: String,
    },
    Dashboard {
        r#type: u8,
        style: u8,
        disabled: bool,
        label: String,
        url: String,
    },
}

#[derive(Debug, Deserialize, Serialize)]
pub(super) struct Components(
    Object<Container>,
    Object<Row<[Object<Select>; 1]>>,
    Object<Row<Vec<Object<Button>>>>,
);

fn valid_text(s: &str, limit: usize) -> bool {
    !s.trim().is_empty()
        && s.chars().count() <= limit
        && !s.chars().any(|c| c.is_control() && c != '\n')
}

impl Container {
    fn valid(&self) -> bool {
        if self.r#type != 17
            || self.spoiler
            || matches!(self.accent_color, Accent::Color(c) if c > 0xff_ffff)
            || !(3..=10).contains(&self.components.len())
        {
            return false;
        }
        let mut total = 0;
        for (index, Object(block)) in self.components.iter().enumerate() {
            match block {
                Block::Text {
                    r#type: 10,
                    content,
                } if index != 1 && valid_text(content, 4000) => {
                    total += content.chars().count();
                }
                Block::Separator {
                    r#type: 14,
                    divider: true,
                    spacing: 1,
                } if index == 1 => {}
                _ => return false,
            }
        }
        total <= 4000
    }
}

impl Select {
    fn valid(&self, prefix: &str) -> bool {
        // Abertura v1 sem cargos, atividade de música ou emojis externos.
        let values = ["category:voice", "category:games", "category:chatbot"];
        self.r#type == 3
            && self.custom_id == format!("{prefix}:area")
            && self.min_values == 1
            && self.max_values == 1
            && !self.disabled
            && self.required
            && valid_text(&self.placeholder, 150)
            && self.options.iter().filter(|c| c.0.default).count() <= 1
            && self.options.iter().zip(values).all(|(Object(c), value)| {
                c.value == value && valid_text(&c.label, 100) && valid_text(&c.description, 100)
            })
    }
}

fn buttons_valid(buttons: &[Object<Button>], prefix: &str) -> bool {
    use Button::*;
    let [Object(Close {
        r#type: 2,
        style: 4,
        disabled: false,
        custom_id,
        emoji,
    }), middle @ .., Object(Dashboard {
        r#type: 2,
        style: 5,
        disabled: false,
        label,
        url,
    })] = buttons
    else {
        return false;
    };
    custom_id == &format!("{prefix}:close")
        && emoji.0.name == "✖️"
        && label == "Dashboard"
        && url == "https://osaka.is-a.bot/"
        && match middle {
            [] => true,
            [Object(Home {
                r#type: 2,
                style: 2,
                disabled: false,
                label,
                custom_id,
            })] => label == "Início" && custom_id == &format!("{prefix}:home"),
            _ => false,
        }
}

impl Components {
    pub(super) fn check(&self, source: HelpSource, actor: &str) -> Result<(), LegacyError> {
        let Self(Object(card), Object(menu), Object(actions)) = self;
        let prefix = format!("help:v1:{}:{actor}:0", source.name());
        if card.valid()
            && menu.r#type == 1
            && menu.components[0].0.valid(&prefix)
            && actions.r#type == 1
            && buttons_valid(&actions.components, &prefix)
        {
            Ok(())
        } else {
            Err(LegacyError::InvalidResponse)
        }
    }
}
