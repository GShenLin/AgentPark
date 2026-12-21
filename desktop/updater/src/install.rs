use crate::manifest::{
    atomic_json, digest_file, release_path, safe_path, verified, FileEntry, Release, MAIN, UPDATER,
};
use crate::runtime::{self, ListenerState};
use crate::source::ReleaseSource;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::{BTreeMap, BTreeSet};
use std::fs::{self, File, OpenOptions};
use std::path::{Path, PathBuf};
use std::sync::atomic::AtomicBool;
use std::time::{Duration, Instant};

pub const STATE: &str = ".agentpark-update";
pub const OFFICIAL_SOURCE: &str = "https://www.agentpark.ren/agentpark/windows/latest.json";

#[derive(Clone, Debug, Serialize)]
pub struct Progress {
    pub phase: &'static str,
    pub index: usize,
    pub total: usize,
}

impl Progress {
    pub fn stage(phase: &'static str) -> Self {
        Self {
            phase,
            index: 0,
            total: 0,
        }
    }

    pub fn download(index: usize, total: usize) -> Self {
        Self {
            phase: "download",
            index,
            total,
        }
    }

    pub fn display_zh(&self) -> String {
        if self.phase == "download" {
            return format!("准备文件 {}/{}", self.index, self.total);
        }
        match self.phase {
            "waiting" => "等待任务完成",
            "installing" => "正在安装更新",
            "stopping" => "正在关闭旧版",
            "verifying" => "正在验证新版服务",
            "rollback" => "升级失败，正在恢复旧版",
            other => other,
        }
        .to_string()
    }
}

#[derive(Clone, Debug, Serialize)]
pub struct PlanDescription {
    pub previous: i64,
    pub version: i64,
    pub changes: Vec<String>,
    pub conflicts: Vec<String>,
    pub bytes: u64,
}

#[derive(Clone, Debug)]
pub struct Plan {
    pub previous: i64,
    pub version: i64,
    pub changes: Vec<String>,
    pub conflicts: Vec<String>,
    pub required: BTreeMap<String, FileEntry>,
}

impl Plan {
    pub fn describe(&self) -> PlanDescription {
        PlanDescription {
            previous: self.previous,
            version: self.version,
            changes: self.changes.clone(),
            conflicts: self.conflicts.clone(),
            bytes: self.required.values().map(|e| e.size).sum(),
        }
    }
}

#[derive(Clone, Debug, Serialize, Deserialize)]
struct JournalItem {
    path: String,
    existed: bool,
    target: Option<String>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
struct Journal {
    version: i64,
    listener: Option<ListenerState>,
    items: Vec<JournalItem>,
    old_health_version: Option<i64>,
}

pub struct DirLock {
    pub state: PathBuf,
    _file: File,
}

pub fn lock_installation(root: &Path) -> Result<DirLock, String> {
    let has_main = safe_path(root, MAIN)?.is_file();
    let has_journal = safe_path(root, &format!("{STATE}/transaction/journal.json"))?.is_file();
    if !has_main && !has_journal {
        return Err("选择的目录中找不到 AgentPark.exe".to_string());
    }
    let state = safe_path(root, STATE)?;
    fs::create_dir_all(&state).map_err(|e| format!("无法创建更新状态目录: {e}"))?;
    let lock_path = safe_path(&state, "lock")?;
    let file = OpenOptions::new()
        .create(true)
        .read(true)
        .write(true)
        .open(&lock_path)
        .map_err(|e| format!("无法打开更新锁文件: {e}"))?;
    file.try_lock()
        .map_err(|_| "另一个更新器正在操作此安装目录".to_string())?;
    Ok(DirLock { state, _file: file })
}

struct BaseRecord {
    version: i64,
    files: BTreeMap<String, FileEntry>,
}

fn installed(root: &Path, release: &Release) -> Result<BaseRecord, String> {
    let current = safe_path(root, &format!("{STATE}/installed.json"))?;
    let main_hash = digest_file(&safe_path(root, MAIN)?)?;
    if current.exists() {
        let raw = fs::read(&current).map_err(|e| format!("读取 installed.json 失败: {e}"))?;
        let env: Value =
            serde_json::from_slice(&raw).map_err(|e| format!("installed.json 格式无效: {e}"))?;
        let prev = verified(&env)?;
        if prev.files.get(MAIN).map(|e| e.sha256.as_str()) != Some(main_hash.as_str()) {
            return Err("安装记录与 AgentPark.exe 不匹配".to_string());
        }
        return Ok(BaseRecord {
            version: prev.version,
            files: prev.files,
        });
    }
    if release.files.get(MAIN).map(|e| e.sha256.as_str()) == Some(main_hash.as_str()) {
        return Ok(BaseRecord {
            version: release.version,
            files: release.files.clone(),
        });
    }
    for base in &release.legacy {
        if base.files.get(MAIN).map(|e| e.sha256.as_str()) == Some(main_hash.as_str()) {
            return Ok(BaseRecord {
                version: base.version,
                files: base.files.clone(),
            });
        }
    }
    Err("当前 AgentPark.exe 与发行清单中的已知版本不匹配".to_string())
}

pub fn plan_update(root: &Path, release: &Release) -> Result<Plan, String> {
    let base = installed(root, release)?;
    let mut plan = Plan {
        previous: base.version,
        version: release.version,
        changes: Vec::new(),
        conflicts: Vec::new(),
        required: BTreeMap::new(),
    };
    if plan.version < plan.previous {
        return Err("更新源版本低于当前版本".to_string());
    }
    let mut names = BTreeSet::new();
    for k in base.files.keys().chain(release.files.keys()) {
        names.insert(k.clone());
    }
    for name in names {
        let before = base.files.get(&name);
        let after = release.files.get(&name);
        if before == after {
            continue;
        }
        let path = safe_path(root, &name)?;
        let local = if path.exists() {
            Some(digest_file(&path)?)
        } else {
            None
        };
        let target = after.map(|e| e.sha256.as_str());
        if local.as_deref() == target {
            continue;
        }
        let before_sha = before.map(|e| e.sha256.as_str());
        if local.as_deref() != before_sha || (name.starts_with("config/") && local.is_some()) {
            if name == MAIN || name == UPDATER {
                return Err(format!("本机程序文件与发行版本不匹配: {name}"));
            }
            plan.conflicts.push(name);
        } else {
            plan.changes.push(name);
        }
        if let Some(entry) = after {
            plan.required.insert(entry.sha256.clone(), entry.clone());
        }
    }
    Ok(plan)
}

pub fn prepare<F: FnMut(&Progress)>(
    root: &Path,
    release: &Release,
    source: &ReleaseSource,
    mut report: F,
) -> Result<Plan, String> {
    let plan = plan_update(root, release)?;
    let cache = safe_path(root, &format!("{STATE}/objects"))?;
    fs::create_dir_all(&cache).map_err(|e| format!("创建对象缓存目录失败: {e}"))?;
    let total = plan.required.len();
    for (idx, entry) in plan.required.values().enumerate() {
        report(&Progress::download(idx + 1, total));
        let _ = safe_path(&cache, &entry.sha256)?;
        let _ = safe_path(&cache, &format!("{}.part", entry.sha256))?;
        source.download(entry, &cache)?;
    }
    Ok(plan)
}

fn replace_file(src: &Path, dest: &Path, temp: &Path) -> Result<(), String> {
    fs::copy(src, temp).map_err(|e| format!("复制更新文件失败 {}: {e}", dest.display()))?;
    if let Some(parent) = dest.parent() {
        fs::create_dir_all(parent).map_err(|e| format!("创建目标目录失败: {e}"))?;
    }
    fs::rename(temp, dest).map_err(|e| {
        let _ = fs::remove_file(temp);
        format!("替换目标文件失败 {}: {e}", dest.display())
    })
}

fn rollback(root: &Path, txn: &Path, journal: &Journal) -> Result<(), String> {
    for item in journal.items.iter().rev() {
        let name = release_path(&item.path)?;
        let dest = safe_path(root, name)?;
        let backup = safe_path(&txn.join("old"), name)?;
        if backup.is_file() {
            if let Some(parent) = dest.parent() {
                fs::create_dir_all(parent).map_err(|e| format!("恢复目录失败: {e}"))?;
            }
            fs::rename(&backup, &dest).map_err(|e| format!("恢复旧文件失败 {name}: {e}"))?;
        } else if !item.existed && dest.exists() {
            if digest_file(&dest)?.as_str() != item.target.as_deref().unwrap_or("") {
                return Err(format!("回退时检测到本地文件已改变: {name}"));
            }
            fs::remove_file(&dest).map_err(|e| format!("删除新文件失败 {name}: {e}"))?;
        }
    }
    Ok(())
}

pub fn recover(root: &Path, state: &Path) -> Result<(), String> {
    let txn = safe_path(state, "transaction")?;
    let journal_path = safe_path(&txn, "journal.json")?;
    if !journal_path.exists() {
        if txn.exists() {
            return Err(format!("发现不完整的更新目录，请检查 {}", txn.display()));
        }
        return Ok(());
    }
    let raw = fs::read(&journal_path).map_err(|e| format!("读取事务日志失败: {e}"))?;
    let journal: Journal =
        serde_json::from_slice(&raw).map_err(|e| format!("事务日志损坏: {e}"))?;
    let committed = safe_path(state, "installed.json")?;
    if committed.exists() {
        let c_raw = fs::read(&committed).map_err(|e| format!("读取 installed.json 失败: {e}"))?;
        let env: Value =
            serde_json::from_slice(&c_raw).map_err(|e| format!("installed.json 无效: {e}"))?;
        if verified(&env)?.version == journal.version {
            fs::remove_dir_all(&txn).map_err(|e| format!("清理事务目录失败: {e}"))?;
            return Ok(());
        }
    }
    let _ = runtime::stop(root, false, None)?;
    rollback(root, &txn, &journal)?;
    if let Some(ref l) = journal.listener {
        runtime::launch(root, Some(l), journal.old_health_version)?;
    }
    fs::remove_dir_all(&txn).map_err(|e| format!("清理回退事务目录失败: {e}"))?;
    Ok(())
}

pub fn install<F: FnMut(&Progress)>(
    root: &Path,
    envelope: &Value,
    source: &ReleaseSource,
    when_idle: bool,
    mut report: F,
    cancel: Option<&AtomicBool>,
) -> Result<PlanDescription, String> {
    let release = verified(envelope)?;
    let lock = lock_installation(root)?;
    let state = &lock.state;
    recover(root, state)?;
    let plan = prepare(root, &release, source, &mut report)?;
    if plan.previous == plan.version {
        return Ok(plan.describe());
    }
    report(&Progress::stage(if when_idle { "waiting" } else { "stopping" }));
    let listener = runtime::stop(root, when_idle, cancel)?;
    let txn = state.join("transaction");
    let mut journal = Journal {
        version: plan.version,
        listener: listener.clone(),
        items: Vec::new(),
        old_health_version: if state.join("installed.json").exists() {
            Some(plan.previous)
        } else {
            None
        },
    };

    let mut apply = || -> Result<Plan, String> {
        report(&Progress::stage("installing"));
        let plan2 = prepare(root, &release, source, |_| {})?;
        fs::create_dir(&txn).map_err(|e| format!("创建事务目录失败: {e}"))?;
        for name in &plan2.changes {
            let target = release.files.get(name).map(|e| e.sha256.clone());
            journal.items.push(JournalItem {
                path: name.clone(),
                existed: safe_path(root, name)?.exists(),
                target,
            });
        }
        atomic_json(&txn.join("journal.json"), &journal)?;
        for item in &journal.items {
            let dest = safe_path(root, &item.path)?;
            let backup = safe_path(&txn.join("old"), &item.path)?;
            if dest.exists() {
                if let Some(parent) = backup.parent() {
                    fs::create_dir_all(parent).map_err(|e| format!("创建备份目录失败: {e}"))?;
                }
                let deadline = Instant::now() + Duration::from_secs(20);
                loop {
                    match fs::rename(&dest, &backup) {
                        Ok(()) => break,
                        Err(e) if e.kind() == std::io::ErrorKind::PermissionDenied => {
                            if Instant::now() >= deadline {
                                return Err(format!("文件被占用，无法替换 {}: {e}", item.path));
                            }
                            std::thread::sleep(Duration::from_millis(250));
                        }
                        Err(e) => return Err(format!("备份文件失败 {}: {e}", item.path)),
                    }
                }
            }
            if let Some(ref sha) = item.target {
                replace_file(&state.join("objects").join(sha), &dest, &txn.join("new.tmp"))?;
            }
        }
        for name in &plan2.conflicts {
            if let Some(entry) = release.files.get(name) {
                let dest = safe_path(state, &format!("conflicts/{}/{name}", plan2.version))?;
                replace_file(&state.join("objects").join(&entry.sha256), &dest, &txn.join("new.tmp"))?;
            }
        }
        report(&Progress::stage("verifying"));
        runtime::launch(root, listener.as_ref(), Some(plan2.version))?;
        atomic_json(&state.join("result.json"), &plan2.describe())?;
        atomic_json(&state.join("source.json"), &source.location)?;
        atomic_json(&state.join("installed.json"), envelope)?;
        Ok(plan2)
    };

    match apply() {
        Ok(final_plan) => {
            let _ = fs::remove_dir_all(&txn);
            for sha in final_plan.required.keys() {
                if let Ok(p) = safe_path(state, &format!("objects/{sha}")) {
                    let _ = fs::remove_file(p);
                }
            }
            Ok(final_plan.describe())
        }
        Err(err) => {
            report(&Progress::stage("rollback"));
            if !journal.items.is_empty() {
                let _ = runtime::stop(root, false, None);
                let _ = rollback(root, &txn, &journal);
            }
            if let Some(ref l) = listener {
                let _ = runtime::launch(root, Some(l), journal.old_health_version);
            }
            if txn.exists() {
                let _ = fs::remove_dir_all(&txn);
            }
            Err(err)
        }
    }
}
