//! Workspace files, configured command profiles and MCP connections.
//! The host applies its policy and approval checks before dispatch.
#![forbid(unsafe_code)]
mod blocking;
mod exec;
mod extract;
mod mcp;
mod ocr;
mod process;
mod render;
mod scope;
mod search;
use search::TextSearch;

use anyhow::{Context, Result, bail, ensure};
use blocking::CallLease;
use serde::Deserialize;
use serde_json::{Value, json};
use std::{
    path::{Path, PathBuf},
    sync::Arc,
};
use tokio::sync::Semaphore;
use uuid::Uuid;

const TEXT_CAP: usize = 200_000;

pub struct Local {
    scope: Arc<scope::Scope>,
    servers: mcp::Servers,
    commands: exec::Profiles,
    slots: Arc<Semaphore>,
}

fn spec(
    name: &str,
    description: &str,
    permission: &str,
    risk: &str,
    properties: Value,
    required: &[&str],
) -> Value {
    json!({"name":name,"description":description,"permission":permission,"risk":risk,
        "parameters":{"type":"object","properties":properties,"required":required,"additionalProperties":false}})
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct List {
    path: Option<PathBuf>,
    #[serde(default)]
    query: String,
    #[serde(default)]
    recursive: bool,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Read {
    path: PathBuf,
    limit: Option<usize>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Write {
    path: PathBuf,
    content: String,
    #[serde(default)]
    overwrite: bool,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Document {
    filename: Option<PathBuf>,
    format: String,
    content: String,
    #[serde(default)]
    title: String,
    #[serde(default)]
    open: bool,
    #[serde(default)]
    overwrite: bool,
}

impl Local {
    pub fn new(root: PathBuf, cfg: &Value) -> Result<Self> {
        Ok(Self {
            scope: Arc::new(scope::Scope::new(&root)?),
            servers: mcp::Servers::new(cfg)?,
            commands: exec::Profiles::new(&root, cfg)?,
            slots: Arc::new(Semaphore::new(4)),
        })
    }

    /// Host-only checks for an independently reviewed, previously approved patch.
    /// The expected versions come from the journal, never from model arguments.
    pub async fn reviewed_patch(
        &self,
        args: &Value,
        apply: bool,
        versions: std::collections::BTreeMap<String, String>,
        guard: impl Send + Sync + 'static,
    ) -> Result<Value> {
        let request = scope::Changes::parse(args, apply)?;
        let slot = self
            .slots
            .clone()
            .try_acquire_owned()
            .context("local workers busy")?;
        let scope = self.scope.clone();
        CallLease::new((slot, guard))
            .run(move || scope.guarded_changes(request, Some(&versions)))
            .await
    }

    pub async fn verify_versions(
        &self,
        versions: std::collections::BTreeMap<String, String>,
    ) -> Result<()> {
        let slot = self.slots.clone().acquire_owned().await?;
        let scope = self.scope.clone();
        CallLease::new(slot)
            .run(move || scope.matches_edits(&versions))
            .await
    }

    /// Device and inode of the open directory used for all workspace I/O.
    /// Re-resolving the configured path could identify a replacement directory.
    pub fn workspace_id(&self) -> Result<(u64, u64)> {
        self.scope.identity()
    }

    /// Check path syntax and semantic limits before any step in a batch
    /// can start. Path identity and symlinks are still checked at the syscall.
    pub fn preflight(name: &str, args: &Value) -> Result<()> {
        match name {
            "list_files" | "search_files" => {
                let query = args["query"].as_str().unwrap_or_default();
                ensure!(
                    query.len() <= 256 && (name != "search_files" || !query.trim().is_empty()),
                    "invalid search query"
                );
                if let Some(path) = args["path"].as_str() {
                    scope::validate(Path::new(path))?;
                }
            }
            "search_text" => {
                let request: TextSearch = serde_json::from_value(args.clone())?;
                request.validate()?;
            }
            "read_file" | "read_attachment" | "write_file" | "ocr_image" => {
                scope::file_name(Path::new(args["path"].as_str().context("missing path")?))?;
            }
            "preview_patch_set" | "apply_patch_set" => {
                scope::Changes::parse(args, name == "apply_patch_set")?;
            }
            "apply_patch" => {
                let patch: scope::Patch = serde_json::from_value(args.clone())?;
                patch.validate()?;
            }
            "run_command" => {
                exec::profile_name(args)?;
            }
            "create_document" => {
                if let Some(file) = args["filename"].as_str() {
                    scope::file_name(Path::new(file))?;
                }
                let content = args["content"].as_str().context("missing content")?;
                ensure!(
                    content.len() <= 256 * 1024 && content.lines().count() <= 5000,
                    "document too large"
                );
            }
            _ => (),
        }
        Ok(())
    }

    pub fn mcp_status(&self) -> Value {
        self.servers.status()
    }

    pub fn check_only(&self, name: &str) -> bool {
        self.commands.check_only(name)
    }
    pub fn tools(&self) -> Vec<Value> {
        let string = json!({"type":"string"});
        let boolean = json!({"type":"boolean"});
        let read = json!({"path":string,"limit":{"type":"integer","minimum":1,"maximum":TEXT_CAP}});
        let list =
            json!({"path":string,"query":{"type":"string","maxLength":256},"recursive":boolean});
        let mut tools = vec![
            spec(
                "list_files",
                "List files in a relative workspace directory, optionally filter by filename.",
                "files_read",
                "read",
                list.clone(),
                &[],
            ),
            spec(
                "search_files",
                "Search workspace filenames recursively (case-insensitive).",
                "files_read",
                "read",
                list,
                &["query"],
            ),
            spec(
                "read_file",
                "Read UTF-8 text or extract text from a workspace DOCX, PPTX, XLSX, ODT, ODP, ODS or PDF.",
                "files_read",
                "read",
                read.clone(),
                &["path"],
            ),
            spec(
                "read_attachment",
                "Read an attachment already imported into the workspace, by relative path.",
                "files_read",
                "read",
                read,
                &["path"],
            ),
            spec(
                "write_file",
                "Write UTF-8 text under an existing workspace directory. Replacing a file needs overwrite=true.",
                "files_write",
                "write",
                json!({"path":string,"content":string,"overwrite":boolean}),
                &["path", "content"],
            ),
            spec(
                "create_document",
                "Create a document in the workspace from headings, paragraphs and lists. Each # heading starts a slide in PPTX.",
                "files_write",
                "write",
                json!({"filename":string,"title":string,"content":string,"format":{"type":"string","enum":["html","docx","pptx","pdf"]},"overwrite":boolean,"open":{"type":"boolean","enum":[false]}}),
                &["content", "format"],
            ),
            spec(
                "office_get_status",
                "Check formats available to local readers and document converters.",
                "files_read",
                "read",
                json!({}),
                &[],
            ),
        ];
        if Path::new("/usr/bin/tesseract").is_file() {
            tools.push(spec("ocr_image","Read text locally from a workspace PNG or JPEG. Use an installed Tesseract language such as eng, chi_sim or chi_sim+eng.","files_read","read",
                json!({"path":string,"language":string,"purpose":{"type":"string","enum":["text_recognition"]}}),&["path"]));
        }
        let mut patch = spec(
            "apply_patch",
            "Replace exactly one non-empty literal old_text in a UTF-8 workspace file. Include enough surrounding text to make the match unique. Use an empty new_text to delete.",
            "files_write",
            "write",
            json!({"path":string,"old_text":{"type":"string","minLength":1,"maxLength":262144},"new_text":{"type":"string","maxLength":262144}}),
            &["path", "old_text", "new_text"],
        );
        patch["permissions"] = json!(["files_read"]);
        let edits = json!({"type":"array","minItems":1,"maxItems":16,"items":patch["parameters"]});
        tools.push(patch);
        tools.push(spec("preview_patch_set",
            "Validate 1 to 16 non-overlapping literal replacements across up to 8 UTF-8 files. Each old_text must occur once in the original file. Returns base for apply_patch_set. Does not write.",
            "files_read","read", json!({"edits":edits}), &["edits"]));
        let mut set = spec(
            "apply_patch_set",
            "Apply the same edits with the exact base from preview_patch_set. Requires fresh approval. Check verified and status before continuing.",
            "files_write",
            "write",
            json!({"base":{"type":"string","minLength":64,"maxLength":64},"edits":edits}),
            &["base", "edits"],
        );
        set["permissions"] = json!(["files_read"]);
        tools.push(set);
        tools.push(spec("search_text","Find literal text in UTF-8 workspace files by directory. Reports 1-based lines and columns. Use path to narrow truncated searches.",
            "files_read","read",json!({"query":{"type":"string","minLength":1,"maxLength":256},"path":string,"limit":{"type":"integer","minimum":1,"maximum":100}}),&["query"]));
        self.commands.tools(&mut tools);
        self.servers.tools(&mut tools);
        tools
    }

    pub async fn call(&self, session: &str, name: &str, args: Value) -> Result<Value> {
        self.call_with_guard(session, name, args, ()).await
    }

    /// Retain the host's workspace admission through any in-flight filesystem
    /// operation, even if the caller stops waiting for the result.
    pub async fn call_with_guard(
        &self,
        _session: &str,
        name: &str,
        args: Value,
        guard: impl Send + Sync + 'static,
    ) -> Result<Value> {
        ensure!(args.is_object(), "expected an object of arguments");
        Self::preflight(name, &args)?;
        let slot = self
            .slots
            .clone()
            .try_acquire_owned()
            .context("local workers busy")?;
        let lease = CallLease::new((slot, guard));
        let scope = self.scope.clone();
        match name {
            "list_files" | "search_files" => {
                let list: List = serde_json::from_value(args)?;
                let search = name == "search_files";
                ensure!(!search || !list.query.trim().is_empty(), "query required");
                lease
                    .run(move || {
                        scope.list(
                            list.path.as_deref().unwrap_or(Path::new(".")),
                            &list.query,
                            search || list.recursive,
                        )
                    })
                    .await
            }
            "read_file" | "read_attachment" => {
                let request: Read = serde_json::from_value(args)?;
                let limit = request.limit.unwrap_or(TEXT_CAP);
                ensure!((1..=TEXT_CAP).contains(&limit), "invalid character limit");
                let path = request.path.clone();
                let data = lease.run(move || scope.read(&request.path)).await?;
                let size = data.len();
                let ext = path
                    .extension()
                    .and_then(|e| e.to_str())
                    .unwrap_or_default()
                    .to_ascii_lowercase();
                let (text, truncated) = match ext.as_str() {
                    "docx" | "pptx" | "xlsx" | "odt" | "odp" | "ods" => {
                        lease
                            .run(move || extract::office(&data, &ext, limit))
                            .await?
                    }
                    "xls" | "ppt" | "doc" => bail!("convert legacy Office formats to OOXML first"),
                    _ => {
                        let bytes = if ext == "pdf" {
                            render::pdf_text(&data).await?
                        } else {
                            data
                        };
                        let mut text = String::from_utf8(bytes).context("expected UTF-8 text")?;
                        ensure!(!text.contains('\0'), "binary content");
                        ensure!(
                            ext != "pdf" || !text.trim().is_empty(),
                            "PDF has no text layer"
                        );
                        let end = text.char_indices().nth(limit).map(|(pos, _)| pos);
                        if let Some(pos) = end {
                            text.truncate(pos);
                        }
                        (text, end.is_some())
                    }
                };
                Ok(json!({"path":path,"bytes":size,"text":text,"truncated":truncated}))
            }
            "preview_patch_set" | "apply_patch_set" => {
                let request = scope::Changes::parse(&args, name == "apply_patch_set")?;
                lease.run(move || scope.changes(request)).await
            }
            "search_text" => {
                let search: TextSearch = serde_json::from_value(args)?;
                lease.run(move || search.run(&scope)).await
            }
            "apply_patch" => {
                let patch: scope::Patch = serde_json::from_value(args)?;
                lease.run(move || scope.patch(patch)).await
            }
            "run_command" => {
                self.commands
                    .run(scope, exec::profile_name(&args)?, &lease)
                    .await
            }
            "write_file" => {
                let request: Write = serde_json::from_value(args)?;
                let mut output = json!({"path":request.path,"bytes":request.content.len()});
                let verified = lease
                    .run(move || {
                        scope.write(&request.path, request.content.as_bytes(), request.overwrite)
                    })
                    .await?;
                output["verified"] = json!(verified);
                Ok(output)
            }
            "create_document" => {
                let request: Document = serde_json::from_value(args)?;
                ensure!(!request.open, "automatic launch is not supported");
                let mut path = request
                    .filename
                    .unwrap_or_else(|| PathBuf::from(format!("clavis-{}", Uuid::new_v4())));
                scope::file_name(&path)?;
                let data =
                    render::render(&request.format, &request.title, &request.content).await?;
                path.set_extension(&request.format);
                let mut output =
                    json!({"path":path,"format":request.format,"bytes":data.len(),"opened":false});
                let verified = lease
                    .run(move || scope.write(&path, &data, request.overwrite))
                    .await?;
                output["verified"] = json!(verified);
                Ok(output)
            }
            "ocr_image" => {
                let request: ocr::Request = serde_json::from_value(args)?;
                let path = request.path.clone();
                let data = lease.run(move || scope.read(&path)).await?;
                ocr::recognize(request, &data).await
            }
            "office_get_status" => {
                ensure!(args == json!({}), "unexpected status arguments");
                Ok(render::status())
            }
            _ => self.servers.call(_session, name, args).await,
        }
    }
}
