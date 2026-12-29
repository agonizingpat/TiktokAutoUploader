import axios from "axios";

export const api = axios.create({
  baseURL: "/api",
  // Required by the API on requests that change data (blocks cross-site requests).
  headers: { "Content-Type": "application/json", "X-Requested-With": "autotok" },
});

/** Pull the most useful message out of an axios/FastAPI error. */
export function errorMessage(e: any): string {
  const detail = e?.response?.data?.detail;
  if (Array.isArray(detail)) return detail.map((d: any) => d.msg ?? String(d)).join("; ");
  return detail ?? e?.message ?? String(e);
}

export interface Account {
  id: number;
  username: string;
  display_name: string | null;
  cookie_path: string;
  has_valid_session: boolean;
  vpn_config_id?: string | null;
  login_status?: string;
  login_detail?: string;
  login_identity?: string;
  login_checked_at?: string | null;
  vpn_ip?: string;
  vpn_status?: string;
  vpn_error?: string;
  vpn_checked_at?: string | null;
  platform?: "tiktok" | "instagram" | string;
  surname?: string;
  import_source?: string;
  proxy: string | null; // masked, e.g. http://user:****@host:port
  created_at: string;
  updated_at: string;
  last_used_at: string | null;
}

export interface Schedule {
  id: number;
  account_id: number;
  source_type: "local" | "youtube";
  source_ref: string;
  title: string;
  options_json: string;
  scheduled_for: string;
  status: "pending" | "running" | "succeeded" | "failed" | "cancelled";
  result_text: string | null;
  /** The last attempt may have posted the video: check TikTok before retrying. */
  publish_uncertain: boolean;
  attempts: number;
  heartbeat_at: string | null;
  created_at: string;
  updated_at: string;
}

export interface VideoFile {
  name: string;
  size_bytes: number;
  modified_at: string;
}

export interface UploadResult {
  ok: boolean;
  message: string;
  video_id: string | null;
  uncertain?: boolean;
}

export interface ProxyTestResult {
  ok: boolean;
  proxy: string | null;
  ip: string | null;
  error: string | null;
}

export interface ZipImportCandidate {
  source_file: string;
  source_index: number;
  account_hint: string | null;
  has_sessionid: boolean;
  tiktok_cookie_count: number;
  auth_cookie_names?: string[];
  non_tiktok_cookie_count?: number;
  expected_uid_hint?: string | null;
  multi_sids_user_count?: number;
  sub_index?: number;
  session_expired?: boolean;
  status: string;
  warnings?: string[];
  already_imported_as?: string | null;
  skip_reason?: string | null;
  platform?: string;
  proposed_name?: string | null;
}

export interface ZipRejected {
  source_file: string;
  source_index: number;
  reason: "ambiguous" | "expired" | "incomplete" | "duplicate" | string;
  detail: string;
  tiktok_cookie_count: number;
}

export interface ZipImportReport {
  json_files_found: number;
  json_files_parsed?: number;
  cookie_collections_found?: number;
  cookie_records_found: number;
  domain_count?: number;
  tiktok_cookie_records: number;
  non_tiktok_cookie_records: number;
  invalid_cookie_records: number;
  duplicate_cookie_records: number;
  expired_cookie_records?: number;
  sessionid_cookie_records?: number;
  sessionid_ss_cookie_records?: number;
  multi_sids_user_ids?: number;
  duplicate_sessions: number;
  independent_session_candidates: number;
  candidates: ZipImportCandidate[];
  rejected?: ZipRejected[];
  files_ignored: string[];
  errors: string[];
  notes?: string[];
}

export interface ZipImportPreview {
  report: ZipImportReport;
  proposed_names: string[];
  existing_account_count: number;
  max_archive_bytes: number;
}

export interface ZipImportResultItem {
  source_file: string;
  source_index: number;
  username: string | null;
  status: "imported" | "already_imported" | "failed" | string;
  account_id: number | null;
  error: string | null;
  reason?: string | null;
  cookie_count?: number;
  verification: string;
  file_preserved?: boolean;
}

export interface ZipImportResult {
  results: ZipImportResultItem[];
  imported_count: number;
  group?: { id: number; name: string } | null;
  already_imported_count?: number;
  failed_count: number;
  verification: string;
  report: ZipImportReport;
}

export const Accounts = {
  list: () => api.get<Account[]>("/accounts").then(r => r.data),
  create: (username: string, display_name?: string) =>
    api.post<Account>("/accounts", { username, display_name }).then(r => r.data),
  remove: (id: number) => api.delete(`/accounts/${id}`),
  importFromDisk: () => api.post<Account[]>("/accounts/import-from-disk").then(r => r.data),
  importJson: (payload: unknown, accountName?: string, sourceName?: string) => api.post<Account>("/accounts/import-json", payload, { params: { ...(accountName ? { account_name: accountName } : {}), ...(sourceName ? { source_name: sourceName } : {}) } }).then(r => r.data),
  vpnStatus: (id: number) => api.get<{ vpn_config_id: string | null; vpn_status: string; vpn_ip: string | null; error?: string | null; detail: string }>(`/accounts/${id}/vpn/status`).then(r => r.data),
  vpnBackfill: () => api.post<{ checked: number; assigned: string[]; failed: string[] }>("/accounts/vpn/backfill").then(r => r.data),
  update: (id: number, patch: { display_name?: string; surname?: string; proxy?: string }) =>
    api.patch<Account>(`/accounts/${id}`, patch).then(r => r.data),
  check: (id: number) =>
    api.post<{ valid: boolean }>(`/accounts/${id}/check`).then(r => r.data),
  browserProfiles: () => api.get<{ profiles: Array<{ username: string; session_id: string; status: string; error: string | null }> }>("/accounts/browser-profiles").then(r => r.data),
  createBrowserProfile: (username: string, display_name?: string) =>
    api.post<Account>("/accounts/browser-profile/create", { username, display_name }).then(r => r.data),
  openBrowserProfile: (id: number) => api.post<{ username: string; session_id: string; status: string; vnc_url: string }>(`/accounts/${id}/browser-profile/open`).then(r => r.data),
  openBrowserProfileVps: (id: number) => api.post<{ username: string; session_id: string; status: string; vnc_url: string }>(`/accounts/${id}/browser-profile/open-vps`).then(r => r.data),
  closeBrowserProfile: (id: number) => api.delete(`/accounts/${id}/browser-profile`).then(r => r.data),
  verifyLogin: (id: number) => api.post<{ queued: boolean; login_status: string }>(`/accounts/${id}/verify-login`).then(r => r.data),
  verifyAll: () => api.post<{ total: number; queued: number; already_running: number; no_session: number; account_ids: number[] }>("/accounts/verify-all").then(r => r.data),
  newUsaVpn: (id: number) => api.post<Account>(`/accounts/${id}/vpn/new-usa`).then(r => r.data),
  importZipPreview: (file: File) => {
    const fd = new FormData();
    fd.append("file", file);
    return api.post<ZipImportPreview>("/accounts/import-zip/preview", fd, { headers: { "Content-Type": "multipart/form-data" } }).then(r => r.data);
  },
  importZipCommit: (file: File, opts: { group_name?: string; surname?: string; platform?: string } = {}) => {
    const fd = new FormData();
    fd.append("file", file);
    const params = Object.fromEntries(Object.entries(opts).filter(([, v]) => v));
    return api.post<ZipImportResult>("/accounts/import-zip/commit", fd, { params, headers: { "Content-Type": "multipart/form-data" } }).then(r => r.data);
  },
};

/** A proxy provider the login page suggests (autotok/proxy_providers.py). */
export interface ProxyProvider {
  key: string;
  name: string;
  tagline: string;
  signup_url: string;
  proxy_format: string;
  steps: string[];
  sponsor: boolean;
}

export const Proxies = {
  test: (payload: { proxy?: string; account_id?: number }) =>
    api.post<ProxyTestResult>("/proxy/test", payload).then(r => r.data),
  providers: () => api.get<ProxyProvider[]>("/proxy/providers").then(r => r.data),
};

export const Schedules = {
  list: () => api.get<Schedule[]>("/schedules").then(r => r.data),
  create: (payload: unknown) => api.post<Schedule>("/schedules", payload).then(r => r.data),
  cancel: (id: number) =>
    api.patch<Schedule>(`/schedules/${id}`, { status: "cancelled" }).then(r => r.data),
  remove: (id: number) => api.delete(`/schedules/${id}`),
  retry: (id: number, confirmUncertain = false) =>
    api
      .patch<Schedule>(`/schedules/${id}`, { status: "pending", confirm_uncertain: confirmUncertain })
      .then(r => r.data),
};

export const Videos = {
  list: () => api.get<VideoFile[]>("/videos").then(r => r.data),
  add: (file: File) => {
    const fd = new FormData();
    fd.append("video", file);
    return api
      .post<VideoFile>("/videos", fd, { headers: { "Content-Type": "multipart/form-data" } })
      .then(r => r.data);
  },
  remove: (name: string) => api.delete(`/videos/${encodeURIComponent(name)}`),
};

export const Uploads = {
  file: (fd: FormData) =>
    api.post<UploadResult>("/uploads/file", fd, {
      headers: { "Content-Type": "multipart/form-data" },
    }).then(r => r.data),
  youtube: (payload: unknown) =>
    api.post<UploadResult>("/uploads/youtube", payload).then(r => r.data),
  library: (payload: unknown) =>
    api.post<UploadResult>("/uploads/library", payload).then(r => r.data),
};

export const Login = {
  start: (username: string, proxy?: string) =>
    api
      .post<{ session_id: string; vnc_url: string }>("/login/browser/start", {
        username,
        proxy: proxy || null,
      })
      .then(r => r.data),
  get: (id: string) => api.get(`/login/browser/${id}`).then(r => r.data),
  cancel: (id: string) => api.delete(`/login/browser/${id}`),
  eventStreamUrl: (id: string) => `/api/login/browser/${id}/events`,
};

export interface FYPConfig {
  id: number;
  name: string;
  duration_seconds: number;
  max_videos: number;
  load_timeout_seconds: number;
  recovery_attempts: number;
  scroll_interval_ms: number;
  target_url: string;
  created_at: string;
  updated_at: string;
}

export interface FYPSession {
  id: string;
  account_id: number;
  username: string | null;
  account_display_name: string | null;
  config_id: number | null;
  status: string;
  target_url: string;
  started_at: string | null;
  ended_at: string | null;
  videos_encountered: number;
  scrolls: number;
  last_activity_at: string | null;
  last_error: string | null;
  vpn_worker_id: string | null;
  created_at: string;
  updated_at: string;
}

export interface FYPOverview {
  configs: FYPConfig[];
  sessions: FYPSession[];
  accounts: Array<{ id: number; username: string; display_name: string | null; has_valid_session: boolean }>;
  summary: Record<string, number>;
  execution: { backend: string; browser_owner: string; worker: string };
}

export const Fyp = {
  overview: () => api.get<FYPOverview>("/fyp/overview").then(r => r.data),
  configs: () => api.get<{ configs: FYPConfig[] }>("/fyp/config").then(r => r.data.configs),
  createConfig: (payload: Partial<FYPConfig> & { name: string }) =>
    api.post<FYPConfig>("/fyp/config", payload).then(r => r.data),
  sessions: () => api.get<{ sessions: FYPSession[] }>("/fyp/sessions").then(r => r.data.sessions),
  createSessionsBulk: (payload: { account_ids: number[]; config_id?: number; target_url?: string; idempotency_key?: string }) =>
    api.post<{ created: { account_id: number; username?: string }[]; existing: { account_id: number; username?: string }[]; failed: { account_id: number; username?: string; reason: string }[] }>("/fyp/sessions/bulk", payload).then(r => r.data),
  createSession: (payload: { account_id: number; config_id?: number; target_url?: string; idempotency_key?: string }) =>
    api.post<{ session: FYPSession; execution_started: boolean }>("/fyp/sessions", payload).then(r => r.data),
  action: (sessionId: string, action: "pause" | "resume" | "stop") =>
    api.post<{ session: FYPSession; action: string; accepted: boolean }>(`/fyp/sessions/${sessionId}/${action}`).then(r => r.data),
};

// ---------- activity (Thought page) ----------------------------------------

export interface ActivityEventItem {
  id: number;
  created_at: string;
  source: string;
  level: "info" | "success" | "warning" | "error" | string;
  account: string | null;
  ref: string | null;
  message: string;
}

export interface ActivityService {
  name: string;
  status: "running" | "stale" | "down" | "unknown" | string;
  last_seen: string | null;
  age_seconds: number | null;
  detail: string;
}

export interface ActivityStatus {
  now: string;
  services: ActivityService[];
  current: {
    uploads: Array<{
      id: number;
      account_id: number;
      username: string | null;
      title: string;
      source_type: string;
      attempts: number;
      scheduled_for: string;
      heartbeat_age_seconds: number | null;
      stale: boolean;
      updated_at: string;
    }>;
    video_link_tasks: Array<{
      id: number;
      account_id: number;
      username: string;
      status: string;
      action_type: string;
      scheduled_for: string;
      attempts: number;
      updated_at: string;
    }>;
    fyp_sessions: Array<{
      id: string;
      account_id: number;
      username: string;
      status: string;
      started_at: string | null;
      last_activity_at: string | null;
      scrolls: number;
      videos_encountered: number;
      duration_seconds: number | null;
      max_videos: number | null;
      last_error: string | null;
      heartbeat_age_seconds: number | null;
    }>;
    logins: Array<{ id: string; username: string; status: string; started_at: string }>;
  };
  queue: {
    uploads_pending: number;
    uploads_running: number;
    next_upload_at: string | null;
    video_link_active: number;
    fyp_active: number;
    failed_total: number;
  };
  last_success: ActivityEventItem | null;
  recent_errors: ActivityEventItem[];
}

export const Activity = {
  status: () => api.get<ActivityStatus>("/activity/status").then(r => r.data),
  events: (params: { limit?: number; before_id?: number; source?: string; level?: string } = {}) =>
    api.get<{ events: ActivityEventItem[] }>("/activity/events", { params }).then(r => r.data.events),
};
