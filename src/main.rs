//! linkvault: a local CLI bookmark manager (single-file version).
//!
//! Commands: add, list, search, open, remove, tags, check, refresh
//! `add` and `refresh` scrape each page's title and description.
//! Data file (Windows): %APPDATA%\linkvault\links.json

use anyhow::{Context, Result, bail};
use clap::{Parser, Subcommand};
use scraper::{Html, Selector};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use std::fs;
use std::io::{Read, Write};
use std::path::{Path, PathBuf};
use std::process::ExitCode;
use std::time::{Duration, SystemTime, UNIX_EPOCH};
use url::Url;

// ---------------------------------------------------------------------------
// Command line definition
// ---------------------------------------------------------------------------

#[derive(Parser)]
#[command(name = "linkvault", version, about = "Local CLI bookmark and link manager")]
struct Cli {
    #[command(subcommand)]
    command: Commands,
}

#[derive(Subcommand)]
enum Commands {
    /// Add a new bookmark (exits with code 2 if the URL already exists)
    Add {
        /// URL to save (must be http or https)
        url: String,
        /// Optional title (defaults to the URL)
        #[arg(long)]
        title: Option<String>,
        /// Comma-separated tags (e.g., --tags rust,cli)
        #[arg(long, value_delimiter = ',')]
        tags: Vec<String>,
        /// Update the existing bookmark if the URL already exists
        #[arg(long)]
        force: bool,
        /// Don't fetch the page title and description from the web
        #[arg(long)]
        no_fetch: bool,
    },
    /// List saved bookmarks
    List {
        /// Filter bookmarks by tag
        #[arg(long)]
        tag: Option<String>,
        /// Print machine-readable JSON
        #[arg(long)]
        json: bool,
    },
    /// Search bookmarks by title, URL, or tag
    Search {
        /// Search term
        query: String,
        /// Print machine-readable JSON
        #[arg(long)]
        json: bool,
    },
    /// Open a bookmark in the default browser by its 1-based list number
    Open {
        /// Bookmark number from `list` or `search`
        index: usize,
    },
    /// Remove a bookmark by its 1-based list number
    Remove {
        /// Bookmark number from `list` or `search`
        index: usize,
    },
    /// Show all tags with their counts
    Tags,
    /// Re-fetch titles and descriptions from the web
    Refresh {
        /// Bookmark number to refresh (default: all whose title is still their URL)
        #[arg(conflicts_with = "all")]
        index: Option<usize>,
        /// Refresh every bookmark and overwrite its title
        #[arg(long)]
        all: bool,
    },
    /// Check every bookmark for dead links (exits with code 3 if any are dead)
    Check {
        /// Print machine-readable JSON
        #[arg(long)]
        json: bool,
    },
}

// ---------------------------------------------------------------------------
// Data model and storage
// ---------------------------------------------------------------------------

#[derive(Serialize, Deserialize, Debug, Clone)]
struct Bookmark {
    url: String,
    title: String,
    tags: Vec<String>,
    /// Unix timestamp (seconds). Missing in files from v0.1, so default to 0.
    #[serde(default)]
    added_at: u64,
    /// Page description scraped from the site. Missing in older files.
    #[serde(default, skip_serializing_if = "String::is_empty")]
    description: String,
}

/// What we scrape from a web page.
#[derive(Debug, Default, PartialEq)]
struct PageInfo {
    title: Option<String>,
    description: Option<String>,
}

/// A bookmark plus its list number, used for `--json` output.
#[derive(Serialize)]
struct Row<'a> {
    number: usize,
    #[serde(flatten)]
    bookmark: &'a Bookmark,
}

#[derive(Debug, PartialEq)]
enum AddOutcome {
    Added,
    Updated,
    Duplicate { existing_title: String },
}

struct Store {
    path: PathBuf,
    items: Vec<Bookmark>,
}

impl Store {
    /// Load bookmarks. A missing file is an empty store; a corrupt file is an
    /// error, so we never silently overwrite the user's data.
    fn load(path: PathBuf) -> Result<Self> {
        let items = match fs::read_to_string(&path) {
            Ok(raw) if raw.trim().is_empty() => Vec::new(),
            Ok(raw) => serde_json::from_str(&raw).with_context(|| {
                format!(
                    "{} is not valid JSON. Fix or move it; refusing to overwrite.",
                    path.display()
                )
            })?,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => Vec::new(),
            Err(e) => {
                return Err(e).with_context(|| format!("could not read {}", path.display()));
            }
        };
        Ok(Self { path, items })
    }

    /// Atomic save: write a temp file in the same directory, flush it to disk,
    /// then rename it over the real file.
    fn save(&self) -> Result<()> {
        let parent = self.path.parent().unwrap_or_else(|| Path::new("."));
        fs::create_dir_all(parent)
            .with_context(|| format!("could not create {}", parent.display()))?;

        let json = serde_json::to_string_pretty(&self.items)?;
        let tmp = self.path.with_extension("json.tmp");

        let mut file = fs::File::create(&tmp)
            .with_context(|| format!("could not create {}", tmp.display()))?;
        file.write_all(json.as_bytes())?;
        file.sync_all()?;
        drop(file);

        fs::rename(&tmp, &self.path)
            .with_context(|| format!("could not replace {}", self.path.display()))?;
        Ok(())
    }

    fn add(
        &mut self,
        raw_url: &str,
        title: Option<String>,
        tags: Vec<String>,
        force: bool,
    ) -> Result<AddOutcome> {
        let trimmed = raw_url.trim().to_string();
        let key = normalize_url(&trimmed)?;
        let tags = clean_tags(tags);
        let title = title
            .map(|t| t.trim().to_string())
            .filter(|t| !t.is_empty());

        let pos = self.position_of(&key);

        match pos {
            Some(i) if !force => Ok(AddOutcome::Duplicate {
                existing_title: self.items[i].title.clone(),
            }),
            Some(i) => {
                let b = &mut self.items[i];
                b.url = trimmed;
                // Only overwrite fields the user actually provided.
                if let Some(t) = title {
                    b.title = t;
                }
                if !tags.is_empty() {
                    b.tags = tags;
                }
                Ok(AddOutcome::Updated)
            }
            None => {
                self.items.push(Bookmark {
                    title: title.unwrap_or_else(|| trimmed.clone()),
                    url: trimmed,
                    tags,
                    added_at: now_unix(),
                    description: String::new(),
                });
                Ok(AddOutcome::Added)
            }
        }
    }

    /// Index of the bookmark whose normalized URL equals `key`.
    fn position_of(&self, key: &str) -> Option<usize> {
        self.items
            .iter()
            .position(|b| normalize_url(&b.url).map(|k| k == key).unwrap_or(false))
    }

    fn set_description(&mut self, raw_url: &str, description: String) {
        if let Ok(key) = normalize_url(raw_url) {
            if let Some(i) = self.position_of(&key) {
                self.items[i].description = description;
            }
        }
    }

    fn filter_by_tag(&self, tag: &str) -> Vec<(usize, &Bookmark)> {
        let tag = tag.trim().to_lowercase();
        self.items
            .iter()
            .enumerate()
            .filter(|(_, b)| b.tags.iter().any(|t| t.eq_ignore_ascii_case(&tag)))
            .collect()
    }

    fn search(&self, query: &str) -> Vec<(usize, &Bookmark)> {
        let q = query.trim().to_lowercase();
        self.items
            .iter()
            .enumerate()
            .filter(|(_, b)| {
                b.title.to_lowercase().contains(&q)
                    || b.url.to_lowercase().contains(&q)
                    || b.description.to_lowercase().contains(&q)
                    || b.tags.iter().any(|t| t.to_lowercase().contains(&q))
            })
            .collect()
    }

    fn get(&self, index_1_based: usize) -> Result<&Bookmark> {
        if index_1_based == 0 || index_1_based > self.items.len() {
            bail!(
                "invalid bookmark number {}. Run `list` to see numbers 1..{}.",
                index_1_based,
                self.items.len()
            );
        }
        Ok(&self.items[index_1_based - 1])
    }

    fn remove(&mut self, index_1_based: usize) -> Result<Bookmark> {
        self.get(index_1_based)?;
        Ok(self.items.remove(index_1_based - 1))
    }

    fn tag_counts(&self) -> Vec<(String, usize)> {
        let mut counts: BTreeMap<String, usize> = BTreeMap::new();
        for b in &self.items {
            for t in &b.tags {
                *counts.entry(t.to_lowercase()).or_default() += 1;
            }
        }
        let mut v: Vec<_> = counts.into_iter().collect();
        v.sort_by(|a, b| b.1.cmp(&a.1).then_with(|| a.0.cmp(&b.0)));
        v
    }
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

/// Windows: C:\Users\<you>\AppData\Roaming\linkvault\links.json
fn store_path() -> PathBuf {
    dirs::data_dir()
        .or_else(dirs::home_dir)
        .unwrap_or_else(|| PathBuf::from("."))
        .join("linkvault")
        .join("links.json")
}

/// v0.1 stored data in ~\.linkvault\links.json. Copy it to the new location
/// once, if the new file doesn't exist yet. The old file is left untouched.
fn migrate_legacy(new_path: &Path) {
    if new_path.exists() {
        return;
    }
    let Some(home) = dirs::home_dir() else { return };
    let old = home.join(".linkvault").join("links.json");
    if !old.exists() {
        return;
    }
    if let Some(parent) = new_path.parent() {
        if fs::create_dir_all(parent).is_err() {
            return;
        }
    }
    if fs::copy(&old, new_path).is_ok() {
        eprintln!(
            "Migrated your bookmarks from {} to {}",
            old.display(),
            new_path.display()
        );
    }
}

fn now_unix() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

/// Validate and canonicalize a URL for duplicate detection.
/// Scheme and host are lowercased by the parser; path and query keep their case.
fn normalize_url(raw: &str) -> Result<String> {
    let mut u = Url::parse(raw.trim()).with_context(|| format!("invalid URL: {raw:?}"))?;
    if !matches!(u.scheme(), "http" | "https") {
        bail!("only http and https URLs are supported (got {:?})", u.scheme());
    }
    u.set_fragment(None);
    let trimmed = u.path().trim_end_matches('/').to_string();
    u.set_path(if trimmed.is_empty() { "/" } else { &trimmed });
    Ok(u.to_string())
}

/// Trim, lowercase, drop empties, and dedupe while keeping order.
fn clean_tags(tags: Vec<String>) -> Vec<String> {
    let mut out: Vec<String> = Vec::new();
    for t in tags {
        let t = t.trim().to_lowercase();
        if !t.is_empty() && !out.contains(&t) {
            out.push(t);
        }
    }
    out
}

/// Returns the HTTP status code, or an error message if the site is unreachable.
/// Tries HEAD first (cheap), then GET, because some servers reject HEAD.
fn check_url(agent: &ureq::Agent, url: &str) -> std::result::Result<u16, String> {
    let mut last: std::result::Result<u16, String> = Err("no attempt made".to_string());
    for method in ["HEAD", "GET"] {
        match agent.request(method, url).call() {
            Ok(resp) => return Ok(resp.status()),
            Err(ureq::Error::Status(code, _)) => last = Ok(code),
            Err(e) => return Err(e.to_string()),
        }
    }
    last
}

/// Never read more than this much of a page (1 MB is plenty for <head>).
const MAX_PAGE_BYTES: u64 = 1_000_000;

fn make_agent() -> ureq::Agent {
    ureq::AgentBuilder::new()
        .timeout(Duration::from_secs(8))
        .user_agent("Mozilla/5.0 (compatible; linkvault)")
        .build()
}

/// Collapse all runs of whitespace (including newlines) into single spaces.
fn clean_text(s: &str) -> String {
    s.split_whitespace().collect::<Vec<_>>().join(" ")
}

fn truncate(s: String, max_chars: usize) -> String {
    if s.chars().count() <= max_chars {
        s
    } else {
        let cut: String = s.chars().take(max_chars).collect();
        format!("{}...", cut.trim_end())
    }
}

/// Pull the title and description out of an HTML document. Pure function, so
/// it can be tested without any network access.
fn parse_page(html: &str) -> PageInfo {
    let doc = Html::parse_document(html);

    let meta = |css: &str| -> Option<String> {
        let selector = Selector::parse(css).ok()?;
        let el = doc.select(&selector).next()?;
        let text = clean_text(el.value().attr("content")?);
        if text.is_empty() { None } else { Some(text) }
    };

    let page_title = || -> Option<String> {
        let selector = Selector::parse("title").ok()?;
        let el = doc.select(&selector).next()?;
        let text = clean_text(&el.text().collect::<String>());
        if text.is_empty() { None } else { Some(text) }
    };

    PageInfo {
        title: page_title()
            .or_else(|| meta(r#"meta[property="og:title"]"#))
            .map(|t| truncate(t, 200)),
        description: meta(r#"meta[property="og:description"]"#)
            .or_else(|| meta(r#"meta[name="description"]"#))
            .map(|d| truncate(d, 300)),
    }
}

/// Download a page (HTML only, size-limited) and extract its title and description.
fn scrape(agent: &ureq::Agent, url: &str) -> Result<PageInfo> {
    let resp = agent.get(url).call().map_err(|e| anyhow::anyhow!("{e}"))?;

    let content_type = resp.content_type().to_string();
    if !content_type.is_empty() && !content_type.contains("html") {
        bail!("not a web page (content type {content_type})");
    }

    let mut bytes = Vec::new();
    resp.into_reader().take(MAX_PAGE_BYTES).read_to_end(&mut bytes)?;
    Ok(parse_page(&String::from_utf8_lossy(&bytes)))
}

fn print_bookmark(index_1_based: usize, b: &Bookmark) {
    let tags_part = if b.tags.is_empty() {
        String::new()
    } else {
        format!(" [{}]", b.tags.join(", "))
    };
    println!("{}: {} - {}{}", index_1_based, b.title, b.url, tags_part);
}

fn print_all(rows: Vec<(usize, &Bookmark)>, empty_msg: &str, json: bool) -> Result<()> {
    if json {
        let out: Vec<Row> = rows
            .into_iter()
            .map(|(i, b)| Row { number: i + 1, bookmark: b })
            .collect();
        println!("{}", serde_json::to_string_pretty(&out)?);
        return Ok(());
    }
    if rows.is_empty() {
        println!("{empty_msg}");
        return Ok(());
    }
    for (idx, b) in rows {
        print_bookmark(idx + 1, b);
    }
    Ok(())
}

// ---------------------------------------------------------------------------
// Program entry
// ---------------------------------------------------------------------------

fn run() -> Result<ExitCode> {
    let cli = Cli::parse();
    let path = store_path();
    migrate_legacy(&path);
    let mut store = Store::load(path)?;

    match cli.command {
        Commands::Add { url, title, tags, force, no_fetch } => {
            let mut title = title;
            let mut description = String::new();

            // Only scrape when we need a title and the URL isn't already saved.
            let already_saved = store.position_of(&normalize_url(&url)?).is_some();
            if title.is_none() && !no_fetch && !already_saved {
                match scrape(&make_agent(), url.trim()) {
                    Ok(page) => {
                        if let Some(t) = &page.title {
                            eprintln!("Fetched title: {t}");
                        }
                        title = page.title;
                        description = page.description.unwrap_or_default();
                    }
                    Err(e) => eprintln!(
                        "Note: could not fetch page info ({e}). Using the URL as the title."
                    ),
                }
            }

            match store.add(&url, title, tags, force)? {
                AddOutcome::Duplicate { existing_title } => {
                    eprintln!(
                        "Duplicate URL skipped: already saved as \"{existing_title}\". \
                         Use --force to update it."
                    );
                    return Ok(ExitCode::from(2));
                }
                AddOutcome::Added => {
                    if !description.is_empty() {
                        store.set_description(&url, description);
                    }
                    store.save()?;
                    println!("Saved bookmark to {}", store.path.display());
                }
                AddOutcome::Updated => {
                    store.save()?;
                    println!("Updated existing bookmark in {}", store.path.display());
                }
            }
        }
        Commands::List { tag, json } => match tag {
            Some(t) => print_all(store.filter_by_tag(&t), "No bookmarks found.", json)?,
            None => print_all(
                store.items.iter().enumerate().collect(),
                "No bookmarks found.",
                json,
            )?,
        },
        Commands::Search { query, json } => {
            let msg = format!("No bookmarks matching \"{}\".", query);
            print_all(store.search(&query), &msg, json)?;
        }
        Commands::Open { index } => {
            let target = store.get(index)?;
            println!("Opening: {} ({})", target.title, target.url);
            open::that(&target.url).context("failed to open URL")?;
        }
        Commands::Remove { index } => {
            let removed = store.remove(index)?;
            store.save()?;
            println!("Removed: {} ({})", removed.title, removed.url);
            println!("Note: bookmark numbers after {} have shifted down by one.", index);
        }
        Commands::Tags => {
            let counts = store.tag_counts();
            if counts.is_empty() {
                println!("No tags yet.");
            }
            for (tag, n) in counts {
                println!("{tag} ({n})");
            }
        }
        Commands::Refresh { index, all } => {
            let targets: Vec<usize> = match index {
                Some(i) => {
                    store.get(i)?;
                    vec![i - 1]
                }
                None => store
                    .items
                    .iter()
                    .enumerate()
                    .filter(|(_, b)| all || b.title == b.url)
                    .map(|(i, _)| i)
                    .collect(),
            };

            if targets.is_empty() {
                println!("Nothing to refresh. Use --all to refresh every bookmark.");
                return Ok(ExitCode::SUCCESS);
            }

            let agent = make_agent();
            let (mut updated, mut failed) = (0usize, 0usize);
            for i in targets {
                let url = store.items[i].url.clone();
                match scrape(&agent, &url) {
                    Ok(page) => {
                        let b = &mut store.items[i];
                        if let Some(t) = page.title {
                            b.title = t;
                        }
                        if let Some(d) = page.description {
                            b.description = d;
                        }
                        updated += 1;
                        println!("OK   {}: {}", i + 1, b.title);
                    }
                    Err(e) => {
                        failed += 1;
                        println!("FAIL {}: {} ({e})", i + 1, url);
                    }
                }
            }
            if updated > 0 {
                store.save()?;
            }
            println!("Refreshed {updated}, failed {failed}.");
        }
        Commands::Check { json } => {
            let agent = make_agent();

            let mut report = Vec::new();
            let mut dead = 0usize;

            for (i, b) in store.items.iter().enumerate() {
                let outcome = check_url(&agent, &b.url);
                let alive = matches!(outcome, Ok(code) if code < 400);
                if !alive {
                    dead += 1;
                }
                let detail = match &outcome {
                    Ok(code) => format!("HTTP {code}"),
                    Err(msg) => msg.clone(),
                };

                if json {
                    report.push(serde_json::json!({
                        "number": i + 1,
                        "title": b.title,
                        "url": b.url,
                        "alive": alive,
                        "detail": detail,
                    }));
                } else {
                    let label = if alive { "OK  " } else { "DEAD" };
                    println!("{label} {}: {} - {} ({detail})", i + 1, b.title, b.url);
                }
            }

            if json {
                println!("{}", serde_json::to_string_pretty(&report)?);
            } else {
                println!("Checked {} bookmarks, {} dead.", store.items.len(), dead);
            }
            if dead > 0 {
                return Ok(ExitCode::from(3));
            }
        }
    }
    Ok(ExitCode::SUCCESS)
}

fn main() -> ExitCode {
    match run() {
        Ok(code) => code,
        Err(err) => {
            eprintln!("Error: {err:#}");
            ExitCode::FAILURE
        }
    }
}

// ---------------------------------------------------------------------------
// Tests (run with `cargo test`)
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;

    fn empty_store() -> Store {
        Store { path: PathBuf::new(), items: Vec::new() }
    }

    #[test]
    fn normalize_keeps_path_case_but_lowercases_host() {
        let a = normalize_url("HTTPS://Example.com/Docs/A").unwrap();
        let b = normalize_url("https://example.com/docs/a").unwrap();
        assert_ne!(a, b);
        assert_eq!(a, "https://example.com/Docs/A");
    }

    #[test]
    fn normalize_ignores_trailing_slash_and_fragment() {
        assert_eq!(
            normalize_url("https://example.com/a/#top").unwrap(),
            normalize_url("https://example.com/a").unwrap()
        );
        assert_eq!(
            normalize_url("https://example.com").unwrap(),
            normalize_url("https://example.com/").unwrap()
        );
    }

    #[test]
    fn normalize_rejects_bad_input() {
        assert!(normalize_url("example.com").is_err());
        assert!(normalize_url("file:///etc/passwd").is_err());
    }

    #[test]
    fn duplicate_is_skipped_without_force() {
        let mut s = empty_store();
        assert_eq!(
            s.add("https://a.com", Some("A".into()), vec![], false).unwrap(),
            AddOutcome::Added
        );
        let out = s.add("https://a.com/", Some("B".into()), vec![], false).unwrap();
        assert_eq!(out, AddOutcome::Duplicate { existing_title: "A".into() });
        assert_eq!(s.items.len(), 1);
    }

    #[test]
    fn force_keeps_title_when_not_provided() {
        let mut s = empty_store();
        s.add("https://a.com", Some("Good title".into()), vec!["x".into()], false)
            .unwrap();
        s.add("https://a.com", None, vec![], true).unwrap();
        assert_eq!(s.items[0].title, "Good title");
        assert_eq!(s.items[0].tags, vec!["x"]);
    }

    #[test]
    fn tags_are_normalized_and_deduped() {
        assert_eq!(
            clean_tags(vec![" Rust ".into(), "rust".into(), "".into(), "CLI".into()]),
            vec!["rust", "cli"]
        );
    }

    #[test]
    fn remove_validates_index() {
        let mut s = empty_store();
        s.add("https://a.com", None, vec![], false).unwrap();
        assert!(s.remove(0).is_err());
        assert!(s.remove(2).is_err());
        assert!(s.remove(1).is_ok());
        assert!(s.items.is_empty());
    }

    #[test]
    fn parse_page_prefers_title_tag_and_cleans_whitespace() {
        let html = r#"<html><head>
            <title>
               Hello   World
            </title>
            <meta property="og:title" content="OG Title">
            <meta name="description" content="A  short
              description">
        </head><body></body></html>"#;
        let info = parse_page(html);
        assert_eq!(info.title.as_deref(), Some("Hello World"));
        assert_eq!(info.description.as_deref(), Some("A short description"));
    }

    #[test]
    fn parse_page_falls_back_to_open_graph() {
        let html = r#"<head><meta property="og:title" content="Only OG">
            <meta property="og:description" content="OG desc"></head>"#;
        let info = parse_page(html);
        assert_eq!(info.title.as_deref(), Some("Only OG"));
        assert_eq!(info.description.as_deref(), Some("OG desc"));
    }

    #[test]
    fn parse_page_handles_missing_data_and_entities() {
        assert_eq!(parse_page("<html><body>nothing</body></html>"), PageInfo::default());
        let info = parse_page("<title>Tom &amp; Jerry</title>");
        assert_eq!(info.title.as_deref(), Some("Tom & Jerry"));
    }

    #[test]
    fn truncate_limits_length() {
        assert_eq!(truncate("abcdef".to_string(), 3), "abc...");
        assert_eq!(truncate("abc".to_string(), 3), "abc");
    }

    #[test]
    fn old_files_without_added_at_still_load() {
        let raw = r#"[{"url":"https://a.com","title":"A","tags":[]}]"#;
        let items: Vec<Bookmark> = serde_json::from_str(raw).unwrap();
        assert_eq!(items[0].added_at, 0);
    }
}