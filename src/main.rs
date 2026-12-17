mod search;
use rmcp::{
    handler::server::{router::Router, tool::ToolRouter, ServerHandler},
    model::{CallToolResult, Content, Implementation, ServerCapabilities, ServerInfo},
    tool, tool_router,
    transport::stdio,
    ServiceExt,
};
use schemars::JsonSchema;
use serde::Deserialize;
use std::{path::PathBuf, time::Instant};

const DEFAULT_TOP_K: usize = 8;

#[derive(Clone)]
struct App {
    root: PathBuf,
    tool_router: ToolRouter<Self>,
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
        pattern(r"^(?!/)(?![A-Za-z]:)(?!.*(?:^|/)(?:\.{1,2})(?:/|$))(?!.*//).+$")
    )]
    path: Option<String>,
}
#[tool_router]
impl App {
    fn new(root: PathBuf) -> Self {
        Self {
            root,
            tool_router: Self::tool_router(),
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
            let x = std::path::Path::new(p);
            if x.is_absolute()
                || p.is_empty()
                || p.split('/')
                    .any(|part| part.is_empty() || part == "." || part == "..")
                || x.components().any(|c| {
                    matches!(
                        c,
                        std::path::Component::ParentDir | std::path::Component::CurDir
                    )
                })
            {
                return Err(rmcp::ErrorData::invalid_params("invalid path", None));
            }
        }
        let started = Instant::now();
        let r = search::search(&self.root, &i.query, k, i.path.as_deref())
            .map_err(|e| rmcp::ErrorData::internal_error(e.to_string(), None))?;
        search::append_usage(&search::UsageRecord {
            repo: search::repository_hash(&self.root),
            duration_ms: started.elapsed().as_millis(),
            top_k: k,
            results: r.results.len(),
            index: match r.index {
                search::IndexState::Reused => "reused",
                search::IndexState::Rebuilt => "rebuilt",
            },
        });
        Ok(CallToolResult::success(vec![Content::text(
            serde_json::to_string(&r.results).unwrap(),
        )]))
    }
}
#[async_trait::async_trait]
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

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn omitted_top_k_uses_recorded_default() {
        assert_eq!(default_top_k(), Some(DEFAULT_TOP_K));
        assert_eq!(DEFAULT_TOP_K, 8);
    }
}

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    let out = std::process::Command::new("git")
        .args(["rev-parse", "--show-toplevel"])
        .output()?;
    if !out.status.success() {
        return Err("not a git repository".into());
    };
    let root = PathBuf::from(String::from_utf8(out.stdout)?.trim());
    Router::new(App::new(root))
        .with_tools(App::tool_router())
        .serve(stdio())
        .await?
        .waiting()
        .await?;
    Ok(())
}
