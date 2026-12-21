use serde::de::{self, Deserializer, IgnoredAny, MapAccess, SeqAccess, Visitor};
use serde::Deserialize;

#[derive(Default)]
pub struct OptString(pub Option<String>);

impl<'de> Deserialize<'de> for OptString {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct OptStringVisitor;
        impl<'de> Visitor<'de> for OptStringVisitor {
            type Value = OptString;
            fn expecting(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
                f.write_str("any JSON value")
            }
            fn visit_str<E: de::Error>(self, v: &str) -> Result<Self::Value, E> {
                Ok(OptString(Some(v.to_string())))
            }
            fn visit_string<E: de::Error>(self, v: String) -> Result<Self::Value, E> {
                Ok(OptString(Some(v)))
            }
            fn visit_bool<E: de::Error>(self, _: bool) -> Result<Self::Value, E> { Ok(OptString(None)) }
            fn visit_i64<E: de::Error>(self, _: i64) -> Result<Self::Value, E> { Ok(OptString(None)) }
            fn visit_u64<E: de::Error>(self, _: u64) -> Result<Self::Value, E> { Ok(OptString(None)) }
            fn visit_f64<E: de::Error>(self, _: f64) -> Result<Self::Value, E> { Ok(OptString(None)) }
            fn visit_unit<E: de::Error>(self) -> Result<Self::Value, E> { Ok(OptString(None)) }
            fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<Self::Value, A::Error> {
                while seq.next_element::<IgnoredAny>()?.is_some() {}
                Ok(OptString(None))
            }
            fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Self::Value, A::Error> {
                while map.next_entry::<IgnoredAny, IgnoredAny>()?.is_some() {}
                Ok(OptString(None))
            }
        }
        deserializer.deserialize_any(OptStringVisitor)
    }
}

#[derive(Default)]
pub struct PartSummary {
    pub is_tool_call: bool,
    pub has_legacy_tool_reply: bool,
}

impl<'de> Deserialize<'de> for PartSummary {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct PartVisitor;
        impl<'de> Visitor<'de> for PartVisitor {
            type Value = PartSummary;
            fn expecting(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
                f.write_str("a message part value")
            }
            fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Self::Value, A::Error> {
                let mut is_tool_call = false;
                let mut has_legacy_tool_reply = false;
                while let Some(key) = map.next_key::<&str>()? {
                    match key {
                        "type" => {
                            if map.next_value::<OptString>()?.0.as_deref() == Some("tool_call") {
                                is_tool_call = true;
                            }
                        }
                        "data" => {
                            if map.next_value::<LegacyDataProbe>()?.is_legacy_tool_reply() {
                                has_legacy_tool_reply = true;
                            }
                        }
                        _ => {
                            let _ = map.next_value::<IgnoredAny>()?;
                        }
                    }
                }
                Ok(PartSummary { is_tool_call, has_legacy_tool_reply })
            }
            fn visit_bool<E: de::Error>(self, _: bool) -> Result<Self::Value, E> { Ok(Default::default()) }
            fn visit_i64<E: de::Error>(self, _: i64) -> Result<Self::Value, E> { Ok(Default::default()) }
            fn visit_u64<E: de::Error>(self, _: u64) -> Result<Self::Value, E> { Ok(Default::default()) }
            fn visit_f64<E: de::Error>(self, _: f64) -> Result<Self::Value, E> { Ok(Default::default()) }
            fn visit_str<E: de::Error>(self, _: &str) -> Result<Self::Value, E> { Ok(Default::default()) }
            fn visit_unit<E: de::Error>(self) -> Result<Self::Value, E> { Ok(Default::default()) }
            fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<Self::Value, A::Error> {
                while seq.next_element::<IgnoredAny>()?.is_some() {}
                Ok(Default::default())
            }
        }
        deserializer.deserialize_any(PartVisitor)
    }
}

#[derive(Default)]
struct PartsField(Vec<PartSummary>);

impl<'de> Deserialize<'de> for PartsField {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct PartsVisitor;
        impl<'de> Visitor<'de> for PartsVisitor {
            type Value = PartsField;
            fn expecting(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
                f.write_str("parts sequence or ignored value")
            }
            fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<Self::Value, A::Error> {
                let mut out = Vec::new();
                while let Some(item) = seq.next_element::<PartSummary>()? {
                    out.push(item);
                }
                Ok(PartsField(out))
            }
            fn visit_bool<E: de::Error>(self, _: bool) -> Result<Self::Value, E> { Ok(Default::default()) }
            fn visit_i64<E: de::Error>(self, _: i64) -> Result<Self::Value, E> { Ok(Default::default()) }
            fn visit_u64<E: de::Error>(self, _: u64) -> Result<Self::Value, E> { Ok(Default::default()) }
            fn visit_f64<E: de::Error>(self, _: f64) -> Result<Self::Value, E> { Ok(Default::default()) }
            fn visit_str<E: de::Error>(self, _: &str) -> Result<Self::Value, E> { Ok(Default::default()) }
            fn visit_unit<E: de::Error>(self) -> Result<Self::Value, E> { Ok(Default::default()) }
            fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Self::Value, A::Error> {
                while map.next_entry::<IgnoredAny, IgnoredAny>()?.is_some() {}
                Ok(Default::default())
            }
        }
        deserializer.deserialize_any(PartsVisitor)
    }
}

#[derive(Default)]
struct LegacyTargetProbe {
    target_type: Option<String>,
    message_id: Option<String>,
}

impl<'de> Deserialize<'de> for LegacyTargetProbe {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct TargetVisitor;
        impl<'de> Visitor<'de> for TargetVisitor {
            type Value = LegacyTargetProbe;
            fn expecting(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
                f.write_str("target object")
            }
            fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Self::Value, A::Error> {
                let mut out = LegacyTargetProbe::default();
                while let Some(key) = map.next_key::<&str>()? {
                    match key {
                        "type" => out.target_type = map.next_value::<OptString>()?.0,
                        "message_id" => out.message_id = map.next_value::<OptString>()?.0,
                        _ => {
                            let _ = map.next_value::<IgnoredAny>()?;
                        }
                    }
                }
                Ok(out)
            }
            fn visit_bool<E: de::Error>(self, _: bool) -> Result<Self::Value, E> { Ok(Default::default()) }
            fn visit_i64<E: de::Error>(self, _: i64) -> Result<Self::Value, E> { Ok(Default::default()) }
            fn visit_u64<E: de::Error>(self, _: u64) -> Result<Self::Value, E> { Ok(Default::default()) }
            fn visit_f64<E: de::Error>(self, _: f64) -> Result<Self::Value, E> { Ok(Default::default()) }
            fn visit_str<E: de::Error>(self, _: &str) -> Result<Self::Value, E> { Ok(Default::default()) }
            fn visit_unit<E: de::Error>(self) -> Result<Self::Value, E> { Ok(Default::default()) }
            fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<Self::Value, A::Error> {
                while seq.next_element::<IgnoredAny>()?.is_some() {}
                Ok(Default::default())
            }
        }
        deserializer.deserialize_any(TargetVisitor)
    }
}

#[derive(Default)]
struct ResponseMetaProbe {
    has_runtime_tool_calls: bool,
}

impl<'de> Deserialize<'de> for ResponseMetaProbe {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct MetaVisitor;
        impl<'de> Visitor<'de> for MetaVisitor {
            type Value = ResponseMetaProbe;
            fn expecting(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
                f.write_str("response_metadata object")
            }
            fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Self::Value, A::Error> {
                let mut has = false;
                while let Some(key) = map.next_key::<&str>()? {
                    if key == "runtime_tool_calls" {
                        let v: serde_json::Value = map.next_value()?;
                        has = match v {
                            serde_json::Value::Null => false,
                            serde_json::Value::Bool(b) => b,
                            serde_json::Value::Number(n) => n.as_f64().map(|x| x != 0.0).unwrap_or(false),
                            serde_json::Value::String(s) => !s.is_empty(),
                            serde_json::Value::Array(a) => !a.is_empty(),
                            serde_json::Value::Object(m) => !m.is_empty(),
                        };
                    } else {
                        let _ = map.next_value::<IgnoredAny>()?;
                    }
                }
                Ok(ResponseMetaProbe { has_runtime_tool_calls: has })
            }
            fn visit_bool<E: de::Error>(self, _: bool) -> Result<Self::Value, E> { Ok(Default::default()) }
            fn visit_i64<E: de::Error>(self, _: i64) -> Result<Self::Value, E> { Ok(Default::default()) }
            fn visit_u64<E: de::Error>(self, _: u64) -> Result<Self::Value, E> { Ok(Default::default()) }
            fn visit_f64<E: de::Error>(self, _: f64) -> Result<Self::Value, E> { Ok(Default::default()) }
            fn visit_str<E: de::Error>(self, _: &str) -> Result<Self::Value, E> { Ok(Default::default()) }
            fn visit_unit<E: de::Error>(self) -> Result<Self::Value, E> { Ok(Default::default()) }
            fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<Self::Value, A::Error> {
                while seq.next_element::<IgnoredAny>()?.is_some() {}
                Ok(Default::default())
            }
        }
        deserializer.deserialize_any(MetaVisitor)
    }
}

#[derive(Default)]
struct LegacyDataProbe {
    kind: Option<String>,
    scope: Option<String>,
    target: LegacyTargetProbe,
    response_metadata: ResponseMetaProbe,
}

impl LegacyDataProbe {
    fn is_legacy_tool_reply(&self) -> bool {
        self.kind.as_deref() == Some("response_metadata")
            && self.scope.as_deref() == Some("final_assistant")
            && self.target.target_type.as_deref() == Some("message")
            && self.target.message_id.as_deref().is_some_and(|s| !s.is_empty())
            && self.response_metadata.has_runtime_tool_calls
    }
}

impl<'de> Deserialize<'de> for LegacyDataProbe {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct DataVisitor;
        impl<'de> Visitor<'de> for DataVisitor {
            type Value = LegacyDataProbe;
            fn expecting(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
                f.write_str("part data object")
            }
            fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Self::Value, A::Error> {
                let mut out = LegacyDataProbe::default();
                while let Some(key) = map.next_key::<&str>()? {
                    match key {
                        "kind" => out.kind = map.next_value::<OptString>()?.0,
                        "scope" => out.scope = map.next_value::<OptString>()?.0,
                        "target" => out.target = map.next_value::<LegacyTargetProbe>()?,
                        "response_metadata" => out.response_metadata = map.next_value::<ResponseMetaProbe>()?,
                        _ => {
                            let _ = map.next_value::<IgnoredAny>()?;
                        }
                    }
                }
                Ok(out)
            }
            fn visit_bool<E: de::Error>(self, _: bool) -> Result<Self::Value, E> { Ok(Default::default()) }
            fn visit_i64<E: de::Error>(self, _: i64) -> Result<Self::Value, E> { Ok(Default::default()) }
            fn visit_u64<E: de::Error>(self, _: u64) -> Result<Self::Value, E> { Ok(Default::default()) }
            fn visit_f64<E: de::Error>(self, _: f64) -> Result<Self::Value, E> { Ok(Default::default()) }
            fn visit_str<E: de::Error>(self, _: &str) -> Result<Self::Value, E> { Ok(Default::default()) }
            fn visit_unit<E: de::Error>(self) -> Result<Self::Value, E> { Ok(Default::default()) }
            fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<Self::Value, A::Error> {
                while seq.next_element::<IgnoredAny>()?.is_some() {}
                Ok(Default::default())
            }
        }
        deserializer.deserialize_any(DataVisitor)
    }
}

pub struct RecordMeta {
    pub id: Option<String>,
    pub role: Option<String>,
    pub parts: Vec<PartSummary>,
}

impl<'de> Deserialize<'de> for RecordMeta {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct RecordVisitor;
        impl<'de> Visitor<'de> for RecordVisitor {
            type Value = RecordMeta;
            fn expecting(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
                f.write_str("a JSON object")
            }
            fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Self::Value, A::Error> {
                let mut id = None;
                let mut role = None;
                let mut parts = Vec::new();
                while let Some(key) = map.next_key::<&str>()? {
                    match key {
                        "id" => {
                            let v: serde_json::Value = map.next_value()?;
                            id = match v {
                                serde_json::Value::String(s) if !s.is_empty() => Some(s),
                                serde_json::Value::Number(n) => Some(n.to_string()),
                                _ => None,
                            };
                        }
                        "role" => role = map.next_value::<OptString>()?.0,
                        "parts" => parts = map.next_value::<PartsField>()?.0,
                        _ => {
                            let _ = map.next_value::<IgnoredAny>()?;
                        }
                    }
                }
                Ok(RecordMeta { id, role, parts })
            }
        }
        deserializer.deserialize_map(RecordVisitor)
    }
}

pub struct IdOnlyRecord {
    pub id: Option<String>,
}

impl<'de> Deserialize<'de> for IdOnlyRecord {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct IdVisitor;
        impl<'de> Visitor<'de> for IdVisitor {
            type Value = IdOnlyRecord;
            fn expecting(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
                f.write_str("a JSON object")
            }
            fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Self::Value, A::Error> {
                let mut id = None;
                while let Some(key) = map.next_key::<&str>()? {
                    if key == "id" {
                        let v: serde_json::Value = map.next_value()?;
                        id = match v {
                            serde_json::Value::String(s) => Some(s),
                            serde_json::Value::Number(n) => Some(n.to_string()),
                            serde_json::Value::Bool(b) => Some(if b { "True" } else { "False" }.into()),
                            _ => None,
                        };
                    } else {
                        let _ = map.next_value::<IgnoredAny>()?;
                    }
                }
                Ok(IdOnlyRecord { id })
            }
        }
        deserializer.deserialize_map(IdVisitor)
    }
}

pub struct RoleOnlyRecord {
    pub role: Option<String>,
}

impl<'de> Deserialize<'de> for RoleOnlyRecord {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct RoleVisitor;
        impl<'de> Visitor<'de> for RoleVisitor {
            type Value = RoleOnlyRecord;
            fn expecting(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
                f.write_str("a JSON object")
            }
            fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Self::Value, A::Error> {
                let mut role = None;
                while let Some(key) = map.next_key::<&str>()? {
                    if key == "role" {
                        role = map.next_value::<OptString>()?.0;
                    } else {
                        let _ = map.next_value::<IgnoredAny>()?;
                    }
                }
                Ok(RoleOnlyRecord { role })
            }
        }
        deserializer.deserialize_map(RoleVisitor)
    }
}
