import { useCallback, useEffect, useState } from "react";
import {
  ApiError,
  fetchInbox,
  fetchProfiles,
  sendReply,
  type Interaction,
  type SocialProfile,
} from "./api";

const PLATFORM_LABEL: Record<string, string> = {
  META_PAGE: "Meta Page",
  INSTAGRAM_BUSINESS: "Instagram",
  TIKTOK_CREATOR: "TikTok",
  YOUTUBE_CHANNEL: "YouTube",
  LINKEDIN_PAGE: "LinkedIn",
};

// 'expired' is recoverable by refresh; 'needs_reauth' and 'revoked' require the
// owner to re-consent. The copy has to tell the operator which it is.
const STATUS_TONE: Record<string, string> = {
  active: "ok",
  expiring_soon: "warn",
  expired: "warn",
  needs_reauth: "bad",
  revoked: "bad",
  disabled: "muted",
};

const STATUS_HINT: Record<string, string> = {
  active: "Healthy",
  expiring_soon: "Refresh due soon",
  expired: "Token expired — refresh",
  needs_reauth: "Reconnect required",
  revoked: "Access revoked by platform",
  disabled: "Disabled by operator",
};

function relative(iso: string): string {
  const d = (Date.now() - new Date(iso).getTime()) / 1000;
  if (d < 60) return `${Math.floor(d)}s ago`;
  if (d < 3600) return `${Math.floor(d / 60)}m ago`;
  if (d < 86400) return `${Math.floor(d / 3600)}h ago`;
  return `${Math.floor(d / 86400)}d ago`;
}

export function ProfilesView({
  profiles,
  selected,
  onSelect,
}: {
  profiles: SocialProfile[];
  selected: string | null;
  onSelect: (id: string | null) => void;
}) {
  if (profiles.length === 0) {
    return <div className="empty">No brand spaces connected yet.</div>;
  }
  return (
    <div className="profile-grid">
      {profiles.map((p) => {
        const tone = STATUS_TONE[p.status] ?? "muted";
        return (
          <button
            key={p.profile_id}
            className={`profile-card ${selected === p.profile_id ? "selected" : ""}`}
            onClick={() =>
              onSelect(selected === p.profile_id ? null : p.profile_id)
            }
          >
            <div className="profile-head">
              <span className={`token-dot ${tone}`} />
              <span className="profile-name">{p.profile_name}</span>
            </div>
            <div className="profile-platform">
              {PLATFORM_LABEL[p.platform] ?? p.platform}
              <span className="muted"> · {p.timezone}</span>
            </div>
            <div className={`token-health ${tone}`}>
              {STATUS_HINT[p.status] ?? p.status}
              {p.days_until_expiry !== null && p.days_until_expiry >= 0 && (
                <span className="muted"> · {p.days_until_expiry}d left</span>
              )}
            </div>
            <div className="profile-foot">
              <span>{p.queued_posts} queued</span>
              <span className={p.unreplied > 0 ? "accent" : "muted"}>
                {p.unreplied} unreplied
              </span>
            </div>
          </button>
        );
      })}
    </div>
  );
}

export default function SocialPane() {
  const [profiles, setProfiles] = useState<SocialProfile[]>([]);
  const [items, setItems] = useState<Interaction[]>([]);
  const [profileFilter, setProfileFilter] = useState<string | null>(null);
  const [active, setActive] = useState<Interaction | null>(null);
  const [draft, setDraft] = useState("");
  const [sending, setSending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      const [p, i] = await Promise.all([
        fetchProfiles(),
        fetchInbox(profileFilter ?? undefined, true),
      ]);
      setProfiles(p);
      setItems(i);
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Load failed");
    }
  }, [profileFilter]);

  useEffect(() => {
    void load();
    const id = setInterval(() => void load(), 15000);
    return () => clearInterval(id);
  }, [load]);

  // Clear the selection when it leaves the filtered list, otherwise the reply
  // pane keeps an item the operator can no longer see in context.
  useEffect(() => {
    if (active && !items.some((i) => i.interaction_id === active.interaction_id)) {
      setActive(null);
      setDraft("");
    }
  }, [items, active]);

  async function submitReply() {
    if (!active || !draft.trim()) return;
    setSending(true);
    setError(null);
    try {
      await sendReply(active.interaction_id, draft.trim());
      setNotice(`Replied to ${active.author_name}`);
      setDraft("");
      setActive(null);
      await load();
      setTimeout(() => setNotice(null), 4000);
    } catch (err) {
      setError(
        err instanceof ApiError && err.status === 409
          ? "Another operator already replied to this."
          : err instanceof Error
            ? err.message
            : "Reply failed",
      );
    } finally {
      setSending(false);
    }
  }

  return (
    <>
      <section className="pane profiles-pane">
        <header className="pane-header">
          <h2>Brand spaces</h2>
          {profileFilter && (
            <button className="ghost sm" onClick={() => setProfileFilter(null)}>
              Clear filter
            </button>
          )}
        </header>
        <ProfilesView
          profiles={profiles}
          selected={profileFilter}
          onSelect={setProfileFilter}
        />
      </section>

      <div className="split">
        <section className="pane">
          <header className="pane-header">
            <h2>Unreplied{profileFilter ? " — filtered" : ""}</h2>
            <span className="muted">{items.length}</span>
          </header>
          <div className="inbox-list">
            {items.length === 0 && <div className="empty">Inbox is clear.</div>}
            {items.map((i) => (
              <button
                key={i.interaction_id}
                className={`inbox-item ${
                  active?.interaction_id === i.interaction_id ? "selected" : ""
                }`}
                onClick={() => {
                  setActive(i);
                  setDraft("");
                  setError(null);
                }}
              >
                <div className="inbox-top">
                  <span className="inbox-author">{i.author_name}</span>
                  <span className="muted">{relative(i.received_at)}</span>
                </div>
                <div className="inbox-body">{i.message_content}</div>
                <div className="inbox-foot muted">
                  {i.profile_name} · {i.kind}
                </div>
              </button>
            ))}
          </div>
        </section>

        <section className="pane reply-pane">
          <header className="pane-header">
            <h2>Reply</h2>
            {notice && <span className="ok-text">{notice}</span>}
          </header>
          {!active ? (
            <div className="empty">Select a message to reply.</div>
          ) : (
            <div className="reply-body">
              <div className="reply-quote">
                <div className="inbox-top">
                  <span className="inbox-author">{active.author_name}</span>
                  <span className="muted">{relative(active.received_at)}</span>
                </div>
                <p>{active.message_content}</p>
                <div className="muted small">
                  {active.profile_name} · {PLATFORM_LABEL[active.platform] ?? active.platform}
                </div>
              </div>

              <textarea
                value={draft}
                onChange={(e) => setDraft(e.target.value)}
                placeholder="Write a reply…"
                rows={6}
                maxLength={8000}
                onKeyDown={(e) => {
                  if ((e.metaKey || e.ctrlKey) && e.key === "Enter") void submitReply();
                }}
              />
              <div className="reply-actions">
                <span className="muted small">
                  {draft.length}/8000 · Ctrl+Enter to send
                </span>
                <button disabled={sending || !draft.trim()} onClick={() => void submitReply()}>
                  {sending ? "Sending…" : "Send reply"}
                </button>
              </div>
              {error && <div className="error">{error}</div>}
            </div>
          )}
        </section>
      </div>
    </>
  );
}
