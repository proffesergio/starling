export interface FleetDevice {
  device_id: string;
  label: string | null;
  model: string | null;
  manufacturer: string | null;
  os_version: string | null;
  status: string;
  seat_state: string | null;
  battery_pct: number | null;
  last_heartbeat_at: string | null;
  online: boolean;
  network_profile: string | null;
  current_task_id: string | null;
  current_scenario: string | null;
}

export interface RunSummary {
  run_id: string;
  task_id: string;
  task_name: string;
  scenario_key: string | null;
  target_package: string;
  device_id: string;
  device_label: string | null;
  attempt: number;
  outcome: string | null;
  task_state: string;
  assertions_passed: number;
  assertions_failed: number;
  started_at: string;
  finished_at: string | null;
}

export interface LogLine {
  id: number;
  observed_at: string;
  level: string;
  message: string;
  payload: Record<string, unknown>;
  device_id: string | null;
}

export interface FleetStats {
  devices_total: number;
  devices_online: number;
  seats_used: number;
  seat_limit: number;
  tasks_queued: number;
  tasks_running: number;
  runs_failed_1h: number;
}

const BASE = import.meta.env.VITE_API_BASE ?? "http://localhost:8080";
const TOKEN_KEY = "starling.token";

export function getToken(): string | null {
  return localStorage.getItem(TOKEN_KEY);
}

export function setToken(token: string | null): void {
  if (token === null) localStorage.removeItem(TOKEN_KEY);
  else localStorage.setItem(TOKEN_KEY, token);
}

export class ApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message);
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const token = getToken();
  const res = await fetch(`${BASE}/api/v1${path}`, {
    ...init,
    headers: {
      "Content-Type": "application/json",
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
      ...init?.headers,
    },
  });

  if (res.status === 401) {
    setToken(null);
    throw new ApiError("Session expired", 401);
  }
  if (!res.ok) {
    // Errors are RFC 7807; fall back to statusText for non-conforming bodies.
    let detail = res.statusText;
    try {
      const body = await res.json();
      detail = body.detail ?? body.title ?? detail;
    } catch {
      /* keep statusText */
    }
    throw new ApiError(detail, res.status);
  }
  if (res.status === 204) return undefined as T;
  return (await res.json()) as T;
}

export async function login(
  tenantSlug: string,
  email: string,
  password: string,
): Promise<void> {
  const res = await request<{ access_token: string }>("/console/login", {
    method: "POST",
    body: JSON.stringify({ tenant_slug: tenantSlug, email, password }),
  });
  setToken(res.access_token);
}

export const fetchFleet = () => request<FleetDevice[]>("/console/fleet");
export const fetchStats = () => request<FleetStats>("/console/stats");

export const fetchRuns = (deviceId?: string) =>
  request<RunSummary[]>(
    `/console/runs?limit=50${deviceId ? `&device_id=${deviceId}` : ""}`,
  );

export const fetchRunLogs = (runId: string, afterId = 0) =>
  request<LogLine[]>(`/console/runs/${runId}/logs?after_id=${afterId}`);

export const fetchTail = (afterId = 0, minLevel = "info") =>
  request<LogLine[]>(
    `/console/logs?after_id=${afterId}&min_level=${minLevel}&limit=200`,
  );

export interface SocialProfile {
  profile_id: string;
  profile_name: string;
  platform: string;
  external_id: string;
  status: string;
  timezone: string;
  avatar_url: string | null;
  token_expires_at: string | null;
  days_until_expiry: number | null;
  granted_scopes: string[];
  queued_posts: number;
  unreplied: number;
}

export interface Interaction {
  interaction_id: string;
  profile_id: string;
  profile_name: string;
  platform: string;
  external_item_id: string;
  kind: string;
  author_name: string;
  message_content: string;
  received_at: string;
  replied_at: string | null;
  reply_text: string | null;
}

export const fetchProfiles = () => request<SocialProfile[]>("/social/profiles");

export const fetchInbox = (profileId?: string, unrepliedOnly = true) =>
  request<Interaction[]>(
    `/social/inbox?unreplied_only=${unrepliedOnly}` +
      (profileId ? `&profile_id=${profileId}` : ""),
  );

export const sendReply = (interactionId: string, replyText: string) =>
  request<{ reply_external_id: string; replied_at: string }>(
    `/social/inbox/${interactionId}/reply`,
    { method: "POST", body: JSON.stringify({ reply_text: replyText }) },
  );

export interface QueuedPost {
  post_id: string;
  profile_id: string;
  profile_name: string;
  post_body_text: string;
  scheduled_publish_time: string;
  delivery_status: string;
  external_post_id: string | null;
  attempt_count: number;
  last_error: string | null;
  has_media: boolean;
}

export interface UploadUrl {
  asset_id: string;
  object_key: string;
  upload_url: string;
  expires_in: number;
}

export const fetchPosts = (profileId?: string) =>
  request<QueuedPost[]>(`/social/posts${profileId ? `?profile_id=${profileId}` : ""}`);

export const cancelPost = (postId: string) =>
  request<QueuedPost>(`/social/posts/${postId}/cancel`, { method: "POST" });

export const schedulePost = (body: {
  profile_id: string;
  post_body_text: string;
  scheduled_publish_time: string;
  media_asset_id?: string;
}) =>
  request<QueuedPost>("/social/posts", {
    method: "POST",
    body: JSON.stringify(body),
  });

export const requestUploadUrl = (
  mimeType: string,
  declaredBytes: number,
  originalName: string,
) =>
  request<UploadUrl>("/social/media/upload-url", {
    method: "POST",
    body: JSON.stringify({
      mime_type: mimeType,
      declared_bytes: declaredBytes,
      original_name: originalName,
    }),
  });

export const completeUpload = (assetId: string) =>
  request<{ state: string; actual_bytes: number }>(
    `/social/media/${assetId}/complete`,
    { method: "POST" },
  );

// The presigned PUT goes straight to storage — no bearer token, the URL
// signature is the authorisation. Bytes never transit the API.
export async function uploadToPresigned(url: string, file: File): Promise<void> {
  const res = await fetch(url, {
    method: "PUT",
    headers: { "Content-Type": file.type },
    body: file,
  });
  if (!res.ok) throw new ApiError(`Upload failed (${res.status})`, res.status);
}
