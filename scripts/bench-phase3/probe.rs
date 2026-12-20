#[allow(dead_code, unused_imports)]
#[path = "../phase3/mod.rs"]
mod search;

use std::io;

#[derive(serde::Deserialize)]
struct Request {
    query: String,
    path: Option<String>,
    stats: bool,
}

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let request: Request = serde_json::from_reader(io::stdin().lock())?;
    let report = search::inspect(
        &std::env::current_dir()?,
        &request.query,
        request.path.as_deref(),
        request.stats,
    )?;
    serde_json::to_writer(io::stdout().lock(), &report)?;
    Ok(())
}
