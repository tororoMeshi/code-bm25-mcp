mod search;
use rmcp::{
    handler::server::{router::Router, ServerHandler},
    model::{CallToolResult, Content, Implementation, ServerCapabilities, ServerInfo},
    tool, tool_router,
    transport::stdio,
    ServiceExt,
};
use schemars::JsonSchema;
use serde::Deserialize;
use std::{path::PathBuf, sync::Arc, time::Instant};
use tokio::sync::Mutex;

const DEFAULT_TOP_K: usize = 8;

#[derive(Clone)]
struct App {
    repo: Arc<str>,
    search: Arc<Mutex<search::Search>>,
    #[cfg(target_os = "linux")]
    sqlite: Option<Arc<Sqlite>>,
}

#[cfg(target_os = "linux")]
struct Sqlite {
    root: PathBuf,
    limits: search::sqlite_ops::Limits,
    slot: Arc<Mutex<()>>,
    requests: Arc<tokio::sync::Semaphore>,
}
fn default_top_k() -> Option<usize> {
    Some(DEFAULT_TOP_K)
}
#[derive(Debug, Deserialize, JsonSchema)]
struct Input {
    #[schemars(length(min = 1))]
    query: String,
    #[schemars(range(min = 1, max = 50), default = "default_top_k")]
    top_k: Option<usize>,
    #[schemars(
        description = "Optional repository-root-relative file or directory prefix. If the relevant subtree is known but the exact file is not, use path to limit the search. Omit path to search the entire repository. Never pass an empty string.",
        pattern(
            r"^(?!/)(?![A-Za-z]:)(?![\s\S]*(?:^|/)(?:\.{1,2})(?:/|$))(?![\s\S]*//)[\s\S]*[^/]$"
        )
    )]
    path: Option<String>,
}
#[tool_router]
impl App {
    fn new(root: PathBuf) -> Self {
        Self {
            repo: search::repository_hash(&root).into(),
            search: Arc::new(Mutex::new(search::Search::new(root))),
            #[cfg(target_os = "linux")]
            sqlite: None,
        }
    }
    #[tool(
        description = "Use for repository-level discovery when the relevant file location is unknown. If a relevant directory or subtree is already known, restrict the search with path. Do not use when an exact file, symbol, or string is already known."
    )]
    async fn search_code(
        &self,
        rmcp::handler::server::wrapper::Parameters(i): rmcp::handler::server::wrapper::Parameters<
            Input,
        >,
    ) -> Result<CallToolResult, rmcp::ErrorData> {
        if i.query.is_empty() {
            return Err(rmcp::ErrorData::invalid_params(
                "query must not be empty",
                None,
            ));
        }
        let k = i.top_k.unwrap_or(DEFAULT_TOP_K);
        if k == 0 || k > 50 {
            return Err(rmcp::ErrorData::invalid_params(
                "top_k must be 1..=50",
                None,
            ));
        }
        if let Some(p) = &i.path {
            if !valid_scope(p) {
                return Err(rmcp::ErrorData::invalid_params("invalid path", None));
            }
        }
        let started = Instant::now();
        #[cfg(target_os = "linux")]
        if let Some(sqlite) = &self.sqlite {
            use search::sqlite_ops::{run, Request};
            let admitted = sqlite.requests.clone().try_acquire_owned().map_err(|_| {
                rmcp::ErrorData::internal_error(
                    "cache_busy: local SQLite search queue is full",
                    None,
                )
            })?;
            let slot = sqlite.slot.clone();
            let permit = if sqlite.limits.wait.is_zero() {
                slot.try_lock_owned().ok()
            } else {
                tokio::time::timeout(sqlite.limits.wait, slot.lock_owned())
                    .await
                    .ok()
            }
            .ok_or_else(|| {
                rmcp::ErrorData::internal_error(
                    "cache_busy: local SQLite search queue wait expired",
                    None,
                )
            })?;
            let sqlite = sqlite.clone();
            let request = Request {
                query: i.query,
                top_k: k,
                path: i.path,
            };
            // Retain the permit and supervise the worker even if the requesting client cancels.
            let result = tokio::spawn(async move {
                run(
                    &sqlite.root,
                    request,
                    sqlite.limits.timeout,
                    (permit, admitted),
                )
                .await
            })
            .await
            .map_err(|err| rmcp::ErrorData::internal_error(err.to_string(), None))?
            .map_err(|err| rmcp::ErrorData::internal_error(err, None))?;
            return response(result);
        }
        // Queue requests before entering the blocking pool. Only one request
        // can scan the working tree or hold temporary search data at a time.
        let mut search = self.search.clone().lock_owned().await;
        let r = tokio::task::spawn_blocking(move || search.search(&i.query, k, i.path.as_deref()))
            .await
            .map_err(|err| rmcp::ErrorData::internal_error(err.to_string(), None))?
            .map_err(|err| rmcp::ErrorData::internal_error(err.to_string(), None))?;
        search::append_usage(&usage_record(&self.repo, started, k, &r));
        response(r)
    }
}

fn usage_record(
    repo: &str,
    started: Instant,
    k: usize,
    result: &search::SearchOutcome,
) -> search::UsageRecord {
    search::UsageRecord {
        repo: repo.to_string(),
        duration_ms: started.elapsed().as_millis(),
        top_k: k,
        results: result.results.len(),
        index: match result.index {
            search::IndexState::Reused => "reused",
            search::IndexState::Rebuilt => "rebuilt",
        },
    }
}

fn response(result: search::SearchOutcome) -> Result<CallToolResult, rmcp::ErrorData> {
    let json = serde_json::to_string(&result.results)
        .map_err(|err| rmcp::ErrorData::internal_error(err.to_string(), None))?;
    Ok(CallToolResult::success(vec![Content::text(json)]))
}
fn valid_scope(path: &str) -> bool {
    !matches!(path.as_bytes(), [b'a'..=b'z' | b'A'..=b'Z', b':', ..])
        && !path.split('/').any(|part| matches!(part, "" | "." | ".."))
        && !(cfg!(windows) && path.contains('\\'))
}

impl ServerHandler for App {
    fn get_info(&self) -> ServerInfo {
        ServerInfo {
            protocol_version: Default::default(),
            capabilities: ServerCapabilities {
                tools: Some(Default::default()),
                ..Default::default()
            },
            server_info: Implementation {
                name: "code-bm25-mcp".into(),
                version: env!("CARGO_PKG_VERSION").into(),
                ..Default::default()
            },
            instructions: None,
        }
    }
}

fn root() -> Result<PathBuf, Box<dyn std::error::Error>> {
    let out = std::process::Command::new("git")
        .args(["rev-parse", "--show-toplevel"])
        .output()?;
    if !out.status.success() {
        return Err("not a git repository".into());
    }
    let output = String::from_utf8(out.stdout)?;
    Ok(PathBuf::from(output.strip_suffix('\n').unwrap_or(&output)))
}

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let mut args = std::env::args_os().skip(1);
    if let Some(arg) = args.next() {
        #[cfg(target_os = "linux")]
        if args.next().is_none() {
            if arg == "--sqlite-worker" {
                return Ok(search::sqlite_ops::worker()?);
            }
            if arg == "--sqlite-prune" {
                search::sqlite_ops::prune(&root()?)?;
                println!("SQLite cache for this working tree pruned");
                return Ok(());
            }
        }
        return Err(format!("unsupported argument: {arg:?}").into());
    }
    let app = match std::env::var("BM25_DIFF_MODE").as_deref() {
        Ok("stock") | Err(std::env::VarError::NotPresent) => App::new(root()?),
        Ok("disk") => {
            #[cfg(not(target_os = "linux"))]
            return Err("BM25_DIFF_MODE=disk requires Linux".into());
            #[cfg(target_os = "linux")]
            {
                let root = root()?.canonicalize()?;
                let mut app = App::new(root.clone());
                app.sqlite = Some(Arc::new(Sqlite {
                    root,
                    limits: search::sqlite_ops::Limits::read()?,
                    slot: Arc::new(Mutex::new(())),
                    requests: Arc::new(tokio::sync::Semaphore::new(2)),
                }));
                app
            }
        }
        _ => return Err("expected BM25_DIFF_MODE=stock or disk".into()),
    };
    tokio::runtime::Builder::new_multi_thread()
        .enable_all()
        .build()?
        .block_on(serve(app))
}

async fn serve(app: App) -> Result<(), Box<dyn std::error::Error>> {
    Router::new(app)
        .with_tools(App::tool_router())
        .serve(stdio())
        .await?
        .waiting()
        .await?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn scope_uses_git_path_components() {
        for path in [
            "", "/src", "src/", "a//b", ".", "a/../b", "x\n/./a", "C:/src",
        ] {
            assert!(!valid_scope(path), "{path:?}");
        }
        assert!(valid_scope("src/日本語\n.rs"));
        #[cfg(unix)]
        assert!(valid_scope("literal\\name"));
    }

    #[test]
    fn omitted_top_k_uses_recorded_default() {
        assert_eq!(default_top_k(), Some(DEFAULT_TOP_K));
        assert_eq!(DEFAULT_TOP_K, 8);
    }
}
