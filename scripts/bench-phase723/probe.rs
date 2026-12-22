#[allow(dead_code, unused_imports)]
#[path = "../search.rs"]
mod search;

use std::io::{self, BufRead, Write};

#[derive(serde::Deserialize)]
struct Request {
    query: String,
    path: Option<String>,
    stats: bool,
}

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let mut backend = search::diagnostic_backend();
    let root = std::env::current_dir()?;
    let stdin = io::stdin().lock();
    let mut stdout = io::stdout().lock();
    if std::env::args().any(|arg| arg == "--sequence") {
        for line in stdin.lines() {
            let request: Request = serde_json::from_str(&line?)?;
            let response = search::inspect(
                &mut backend,
                &root,
                &request.query,
                request.path.as_deref(),
                request.stats,
            );
            match response {
                Ok(report) => serde_json::to_writer(&mut stdout, &report)?,
                Err(error) => serde_json::to_writer(
                    &mut stdout,
                    &serde_json::json!({"error": error.to_string()}),
                )?,
            }
            writeln!(stdout)?;
            stdout.flush()?;
        }
    } else {
        let request: Request = serde_json::from_reader(stdin)?;
        let report = search::inspect(
            &mut backend,
            &root,
            &request.query,
            request.path.as_deref(),
            request.stats,
        )?;
        serde_json::to_writer(stdout, &report)?;
    }
    Ok(())
}
