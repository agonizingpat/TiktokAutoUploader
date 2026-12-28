import { api } from "./client";

export interface AccountGroup {
  id: number;
  name: string;
  color: string;
  notes: string;
  account_ids: number[];
  account_count: number;
  created_at: string;
  updated_at: string;
}

export const Groups = {
  list: () => api.get<AccountGroup[]>("/account-groups").then(r => r.data),
  create: (p: { name: string; color?: string; notes?: string; account_ids?: number[] }) =>
    api.post<AccountGroup>("/account-groups", p).then(r => r.data),
  update: (id: number, p: { name?: string; color?: string; notes?: string }) =>
    api.patch<AccountGroup>("/account-groups/" + id, p).then(r => r.data),
  members: (id: number, account_ids: number[], mode: "add" | "remove" | "set") =>
    api.post<AccountGroup>("/account-groups/" + id + "/members", { account_ids, mode }).then(r => r.data),
  remove: (id: number) => api.delete("/account-groups/" + id),
};

export type VideoStep = "like" | "save" | "copy";
export const STEP_ORDER: VideoStep[] = ["like", "save", "copy"];
export type TaskStatus = "scheduled" | "running" | "succeeded" | "failed" | "cancelled";

export interface VideoLinkTask {
  id: number;
  account_id: number;
  username: string;
  video_url: string;
  action_type: string;
  scheduled_for: string;
  status: TaskStatus;
  copied_url: string | null;
  result_text: string | null;
  attempts: number;
  completed_at: string | null;
  created_at: string;
  started_at?: string | null;
  campaign_id: string | null;
  campaign_step: number | null;
  campaign_total: number | null;
}

export interface CampaignPayload {
  video_urls: string[];
  actions: VideoStep[];
  account_ids: number[];
  group_ids: number[];
  repeat_count: number;
  interval_minutes: number;
  start_at?: string;
}

export interface CampaignResult {
  campaign_id: string;
  created: number;
  skipped_accounts: string[];
  accounts_used: number;
}

export const VideoLinks = {
  list: () => api.get<VideoLinkTask[]>("/video-link-tasks").then(r => r.data),
  campaign: (p: CampaignPayload) => api.post<CampaignResult>("/video-link-tasks/campaign", p).then(r => r.data),
  cancelCampaign: (id: string) => api.post<{ cancelled: number }>("/video-link-tasks/campaign/" + id + "/cancel").then(r => r.data),
  deleteCampaign: (id: string) => api.delete<{ deleted: number }>("/video-link-tasks/campaign/" + id).then(r => r.data),
  cancel: (id: number) => api.post("/video-link-tasks/" + id + "/cancel").then(r => r.data),
  retry: (id: number) => api.post("/video-link-tasks/" + id + "/retry").then(r => r.data),
  remove: (id: number) => api.delete("/video-link-tasks/" + id),
};

const LEGACY: Record<string, string> = { save_and_copy: "save+copy", like_and_copy: "like+copy", save_like_copy: "like+save+copy" };

export function parseSteps(action: string): VideoStep[] {
  const parts = (LEGACY[action] ?? action).split("+");
  return STEP_ORDER.filter(s => parts.includes(s));
}
