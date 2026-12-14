//! Expand only prost derives. The published crate retains ordinary Rust derives.
include!(concat!(env!("OUT_DIR"), "/bindings.rs"));
