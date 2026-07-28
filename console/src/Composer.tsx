import { useCallback, useEffect, useMemo, useState } from "react";
import {
  ApiError,
  cancelPost,
  completeUpload,
  fetchPosts,
  fetchProfiles,
  requestUploadUrl,
  schedulePost,
  uploadToPresigned,
  type QueuedPost,
  type SocialProfile,
} from "./api";

const ACCEPTED = "image/jpeg,image/png,image/webp,video/mp4";
const MAX_BYTES = 1024 * 1024 * 1024;

// Only these statuses can still be cancelled.
const CANCELLABLE = new Set(["pending"]);

function statusTone(s: string): string {
  if (s === "success") return "ok";
  if (s === "failed") return "bad";
  if (s === "processing") return "warn";
  if (s === "cancelled") return "muted";
  return "accent";
}

function localDatetimeValue(offsetMinutes: number): string {
  const d = new Date(Date.now() + offsetMinutes * 60_000);
  // datetime-local wants no timezone suffix and minute precision.
  const pad = (n: number) => String(n).padStart(2, "0");
  return (
    `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}` +
    `T${pad(d.getHours())}:${pad(d.getMinutes())}`
  );
}

export default function Composer() {
  const [profiles, setProfiles] = useState<SocialProfile[]>([]);
  const [posts, setPosts] = useState<QueuedPost[]>([]);
  const [profileId, setProfileId] = useState<string>("");
  const [body, setBody] = useState("");
  const [when, setWhen] = useState(localDatetimeValue(30));
  const [file, setFile] = useState<File | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const publishable = useMemo(
    () => profiles.filter((p) => ["active", "expiring_soon"].includes(p.status)),
    [profiles],
  );

  const load = useCallback(async () => {
    try {
      const [p, q] = await Promise.all([fetchProfiles(), fetchPosts()]);
      setProfiles(p);
      setPosts(q);
      setProfileId((cur) => cur || p.find((x) => x.status === "active")?.profile_id || "");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Load failed");
    }
  }, []);

  useEffect(() => {
    void load();
    const id = setInterval(() => void load(), 15000);
    return () => clearInterval(id);
  }, [load]);

  async function submit() {
    if (!profileId || !body.trim()) return;
    setBusy(true);
    setError(null);
    try {
      let assetId: string | undefined;
      if (file) {
        if (file.size > MAX_BYTES) throw new Error("File exceeds 1 GB limit.");
        const u = await requestUploadUrl(file.type, file.size, file.name);
        await uploadToPresigned(u.upload_url, file);
        await completeUpload(u.asset_id);
        assetId = u.asset_id;
      }
      await schedulePost({
        profile_id: profileId,
        post_body_text: body.trim(),
        scheduled_publish_time: new Date(when).toISOString(),
        media_asset_id: assetId,
      });
      setNotice("Post scheduled");
      setBody("");
      setFile(null);
      await load();
      setTimeout(() => setNotice(null), 4000);
    } catch (err) {
      setError(
        err instanceof ApiError ? err.message : err instanceof Error ? err.message : "Failed",
      );
    } finally {
      setBusy(false);
    }
  }

  async function onCancel(id: string) {
    try {
      await cancelPost(id);
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Cancel failed");
    }
  }

  return (
    <div className="split">
      <section className="pane composer-pane">
        <header className="pane-header">
          <h2>Compose</h2>
          {notice && <span className="ok-text">{notice}</span>}
        </header>
        <div className="composer-body">
          <label className="field">
            Brand space
            <select value={profileId} onChange={(e) => setProfileId(e.target.value)}>
              <option value="" disabled>
                Select a page…
              </option>
              {publishable.map((p) => (
                <option key={p.profile_id} value={p.profile_id}>
                  {p.profile_name}
                </option>
              ))}
            </select>
          </label>
          {publishable.length === 0 && (
            <div className="hint bad">
              No publishable pages. Connect one, or a page needs re-auth.
            </div>
          )}

          <label className="field">
            Post text
            <textarea
              rows={7}
              value={body}
              maxLength={63206}
              placeholder="What's the update?"
              onChange={(e) => setBody(e.target.value)}
            />
            <span className="muted small">{body.length} characters</span>
          </label>

          <label className="field">
            Media (optional)
            <input
              type="file"
              accept={ACCEPTED}
              onChange={(e) => setFile(e.target.files?.[0] ?? null)}
            />
            {file && (
              <span className="muted small">
                {file.name} · {(file.size / 1024).toFixed(0)} KB
              </span>
            )}
          </label>

          <label className="field">
            Publish at
            <input
              type="datetime-local"
              value={when}
              min={localDatetimeValue(2)}
              onChange={(e) => setWhen(e.target.value)}
            />
          </label>

          {error && <div className="error">{error}</div>}
          <button disabled={busy || !profileId || !body.trim()} onClick={() => void submit()}>
            {busy ? "Scheduling…" : "Schedule post"}
          </button>
        </div>
      </section>

      <section className="pane">
        <header className="pane-header">
          <h2>Scheduled &amp; sent</h2>
          <span className="muted">{posts.length}</span>
        </header>
        <div className="queue-list">
          {posts.length === 0 && <div className="empty">Nothing scheduled.</div>}
          {posts.map((p) => (
            <div key={p.post_id} className="queue-item">
              <div className="queue-top">
                <span className={`pill ${statusTone(p.delivery_status)}`}>
                  {p.delivery_status}
                </span>
                <span className="muted small">{p.profile_name}</span>
                {p.has_media && <span className="badge">media</span>}
                <span className="muted small queue-when">
                  {new Date(p.scheduled_publish_time).toLocaleString()}
                </span>
              </div>
              <div className="queue-body">{p.post_body_text}</div>
              {p.last_error && <div className="queue-err">{p.last_error}</div>}
              {CANCELLABLE.has(p.delivery_status) && (
                <button className="ghost sm" onClick={() => void onCancel(p.post_id)}>
                  Cancel
                </button>
              )}
            </div>
          ))}
        </div>
      </section>
    </div>
  );
}
