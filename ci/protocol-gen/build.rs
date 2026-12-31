use std::error::Error;
use std::fs;
use std::path::{Path, PathBuf};

fn schemas(root: &Path) -> std::io::Result<Vec<PathBuf>> {
    let mut paths = Vec::new();
    for entry in fs::read_dir(root)? {
        let path = entry?.path();
        if path.is_dir() {
            paths.extend(schemas(&path)?);
        } else if path.extension().is_some_and(|ext| ext == "proto") {
            paths.push(path);
        }
    }
    paths.sort();
    Ok(paths)
}

fn main() -> Result<(), Box<dyn Error>> {
    let root = Path::new("../../crates/running-process-protocol/proto");
    println!("cargo:rerun-if-changed={}", root.display());
    let descriptors = protox::compile(schemas(root)?, [root])?;
    let out = PathBuf::from(std::env::var_os("OUT_DIR").unwrap());
    prost_build::compile_fds(descriptors)?;
    let mut bindings = String::new();
    for (module, package) in [
        ("independent_spawn", "independent_spawn.v1"),
        ("daemon", "daemon.v1"),
        ("broker_v1", "broker.v1"),
        ("broker_v2", "broker.v2"),
    ] {
        bindings.push_str(&format!("pub mod {module} {{\n"));
        let source = fs::read_to_string(out.join(format!("running_process.{package}.rs")))?;
        for line in source.lines() {
            // Preserve built-in derives for stable Rust, without expanding
            // compiler-private Clone, PartialEq etc. implementations.
            if let Some(attrs) = line.trim().strip_prefix("#[derive(") {
                let (standard, prost) = attrs.split_once(", ::prost::").ok_or(line)?;
                bindings.push_str(&format!(
                    "#[doc = \"DERIVE:{standard}\"]\n#[derive(::prost::{prost}\n"
                ));
            } else {
                bindings.push_str(line);
                bindings.push('\n');
            }
        }
        bindings.push_str("}\n");
    }
    fs::write(out.join("bindings.rs"), bindings)?;
    Ok(())
}
