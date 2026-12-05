import { invoke } from "@tauri-apps/api/core";

export interface HealthInfo {
  models: number;
  contexts: number;
  engine: string;
  /** Chế độ Scrapling đang chạy: fetcher | stealthy | dynamic. */
  mode: string;
}

export interface ModelInfo {
  id: string;
  ready?: boolean;
  capability?: string;
}

export interface WebsiteInfo {
  id: string;
  slug: string;
  title: string;
  url: string;
  hosts: string[];
  operations: string[];
  history_slugs: string[];
  models: ModelInfo[];
  runtime: "legacy" | "module" | "not_configured";
  unhealthy: boolean;
}

export async function fetchWebsites(key: string): Promise<WebsiteInfo[]> {
  const base = await apiBase();
  const response = await fetch(base + "/admin/websites", { headers: headers(key) });
  return (await asJson(response)).websites;
}

export async function addWebsite(key: string, domain: string): Promise<{ id: string; created: boolean }> {
  const base = await apiBase();
  return asJson(await fetch(base + "/admin/websites", {
    method: "POST", headers: headers(key), body: JSON.stringify({ domain }),
  }));
}

export async function fetchWebsiteAgentBrief(key: string, site: string, requirement: string): Promise<string> {
  const base = await apiBase();
  const result = await asJson(await fetch(base + "/admin/websites/" + encodeURIComponent(site) + "/agent-brief", {
    method: "POST", headers: headers(key), body: JSON.stringify({ requirement }),
  }));
  return result.brief;
}

export async function generateWebsiteImage(key: string, model: string, prompt: string,
  headed: boolean, accountId?: number): Promise<string> {
  const base = await apiBase();
  const response = await fetch(base + "/v1/images/generations", {
    method: "POST", headers: headers(key, headed, "", accountId),
    body: JSON.stringify({ model, prompt, n: 1, response_format: "url" }),
  });
  await asJson(response);
  const sessionId = response.headers.get("X-Chat2api-Session-Id");
  if (!sessionId) throw new Error("Ảnh đã tạo nhưng response thiếu session ID. Kiểm tra lịch sử phiên.");
  return sessionId;
}

export interface TrialStatus {
  limit: number;
  used: number;
}

export interface RecipeInfo {
  loaded?: boolean;
  enabled?: boolean;
  slug: string;
  models: string[];
  unhealthy: boolean;
  type?: string;
  accounts?: number;
  account_names?: string[];
  trial?: TrialStatus | null;
  /** Chỉ có ở BrowserRecipe — trang Integrations dùng để gộp account vào hàng. */
  domain?: string;
  url?: string;
}

export interface LogEntry {
  id: number;
  ts: number;
  level: string;
  message: string;
}

/** Loại thao tác trong một đoạn ghi. Khớp `chat2api/flows.py`.
 *
 * Là `string` chứ không phải union bốn giá trị: recipe đặt được flow tên riêng
 * (`deep_research`, `canvas`…) và UI phải mang được những tên đó. Bốn tên dưới
 * đây chỉ là các flow CÓ SẴN, dùng để gợi ý và để xếp thứ tự hiển thị. */
export type FlowKind = string;

/** Flow có sẵn, đúng thứ tự hiển thị của `flows.FLOW_KINDS`. */
export const FLOW_KINDS: FlowKind[] = ["select_model", "text", "image", "video"];

/** Hình dạng kết quả mà một flow tự đặt tên phải khai qua `type`. */
export const FLOW_TYPES = ["text", "image", "video"] as const;

const BUILTIN_FLOW_LABELS: Record<string, string> = {
  select_model: "Chọn model",
  text: "Generate text",
  image: "Generate image",
  video: "Generate video",
};

/** Nhãn hiển thị; flow tự đặt tên hiện chính tên của nó. Khớp `flow_label`. */
export function flowLabel(kind: FlowKind): string {
  return BUILTIN_FLOW_LABELS[kind] ?? kind;
}

/** Giữ tên cũ cho code đang đọc trực tiếp — tra tên lạ sẽ ra `undefined`, nên
 * chỗ nào hiển thị cho người dùng thì gọi `flowLabel` chứ đừng tra bảng này. */
export const FLOW_LABELS = BUILTIN_FLOW_LABELS;

/** Tên flow hợp lệ không — khớp `FLOW_NAME_RE` phía server. */
export function flowNameOk(name: string): boolean {
  return FLOW_KINDS.includes(name) || /^[a-z][a-z0-9_]{0,39}$/.test(name);
}

/** Flow có sẵn trước, tên tự đặt giữ thứ tự khai báo. Khớp `ordered_flows`. */
export function orderedFlows(names: Iterable<FlowKind>): FlowKind[] {
  const seen = [...new Set(names)];
  return [
    ...FLOW_KINDS.filter((k) => seen.includes(k)),
    ...seen.filter((k) => !FLOW_KINDS.includes(k)),
  ];
}

/** Một đoạn đã ghi trong phiên: ghi cho việc gì và bắt được bao nhiêu thao tác. */
export interface RecordSegment {
  flow: FlowKind;
  events: number;
  open: boolean;
}

export interface JobStatus {
  status: string;
  kind?: string;
  log: string[];
  can_complete_login?: boolean;
  can_finish_record?: boolean;
  slug?: string;
  /** Đoạn đang ghi, null khi không ghi đoạn nào. */
  segment?: FlowKind | null;
  segments?: RecordSegment[];
}

export interface AccountInfo {
  name: string;
  size: number;
  updated_at: number;
}

/** Account thuộc về domain, không thuộc recipe: mọi recipe trong `recipes` dùng chung. */
export interface DomainAccounts {
  domain: string;
  accounts: AccountInfo[];
  recipes: string[];
}

export interface SettingField {
  key: string;
  type: "int" | "bool" | "str" | "secret" | "choice";
  value: string;
  label: string;
  group: string;
  apply: "reload" | "restart";
  help?: string;
  choices?: string[];
  is_set?: boolean;
  /** Giá trị đang dùng đến từ đâu: biến môi trường/.env, bảng `setting`, hay default. */
  source?: "env" | "db" | "default";
  /** true ⇒ .env đang ghim khoá này, lưu từ UI sẽ không đổi được giá trị đang chạy. */
  env_locked?: boolean;
}

/** Một hàng trong bảng `api_key`. Key thô chỉ tồn tại trong response lúc tạo. */
export interface ApiKeyInfo {
  id: number;
  label: string;
  key_prefix: string;
  scopes: string[];
  created_at: number;
  last_used_at: number | null;
  revoked_at: number | null;
}

export interface ApiKeyList {
  keys: ApiKeyInfo[];
  /** false khi kho SQLite chưa mở — lúc đó không tạo được key nào. */
  persisted: boolean;
  /** Số key đến từ CHAT2API_KEYS: không liệt kê được, chỉ đếm. */
  bootstrap_keys: number;
  enforced: boolean;
}

export interface RequestRoute {
  id: number;
  session_id: string | null;
  model_public_id: string;
  recipe_slug: string | null;
  account_label: string | null;
  profile_name: string | null;
  domain: string | null;
  status: "running" | "ok" | "error" | "timeout" | "trial_limit" | "cancelled";
  started_at: number;
  ttfb_ms: number | null;
  duration_ms: number | null;
  stream: number;
  fallback_used: number;
  error_code: string | null;
}

export interface SessionDistribution {
  recipe_slug: string;
  profile_name: string;
  account_label: string;
  domain: string;
  sessions: number;
  active: number;
  errors: number;
}

export interface Overview {
  engine: string;
  mode: string;
  contexts: number;
  models: number;
  recipes: number;
  browser_recipes: number;
  unhealthy: string[];
  domains: number;
  accounts: number;
  open_browsers: string[];
  request_routes: RequestRoute[];
  requests_last_minute: number;
  session_distribution: SessionDistribution[];
  routes_persisted: boolean;
}

const FALLBACK_BASE_URL = "http://127.0.0.1:8100";

/** Resolves the chat2api server URL. Order: `?api=` URL param (per load),
 * `localStorage.c2a_api_base` (persisted dev override — useful when the
 * default 8100 is blocked by Windows reserved ranges), then the Tauri host's
 * sidecar port, then the default dev port when running outside Tauri. */
export async function apiBase(): Promise<string> {
  const fromQuery = typeof location !== "undefined"
    ? new URLSearchParams(location.search).get("api")
    : null;
  const override = fromQuery
    ?? (typeof localStorage !== "undefined" ? localStorage.getItem("c2a_api_base") : null);
  if (override) {
    return override.replace(/\/+$/, "");
  }
  try {
    // Restart from the tray may pick a new port when the old one was taken.
    // Always ask the host instead of retaining the sidecar's previous port.
    return await invoke<string>("api_base_url");
  } catch {
    return FALLBACK_BASE_URL;
  }
}

function headers(key: string, headed?: boolean, sessionId = "", accountId?: number): HeadersInit {
  const h: Record<string, string> = { "Content-Type": "application/json" };
  if (key) h["Authorization"] = "Bearer " + key;
  // Gửi cả "false" chứ không chỉ "true": bỏ header đi nghĩa là "tuỳ server"
  // (API_HEADED rồi tới ô Chạy ẩn của profile), mà ô chọn ở Settings là ý muốn
  // dứt khoát của người dùng cho request gửi từ desktop.
  if (headed !== undefined) h["X-Chat2api-Headed"] = headed ? "true" : "false";
  if (sessionId) h["X-Chat2api-Session-Id"] = sessionId;
  if (accountId != null) h["X-Chat2api-Account-Id"] = String(accountId);
  return h;
}

async function asJson(r: Response): Promise<any> {
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data?.error?.message || r.statusText);
  return data;
}

export async function fetchHealth(): Promise<HealthInfo> {
  const base = await apiBase();
  const r = await fetch(base + "/health");
  if (!r.ok) throw new Error(r.statusText);
  return r.json();
}

export async function fetchModels(key: string): Promise<ModelInfo[]> {
  const base = await apiBase();
  const r = await fetch(base + "/v1/models", { headers: headers(key) });
  const data = await asJson(r);
  return ((data.data ?? []) as ModelInfo[]).filter((m) => m.ready !== false);
}

/** File/ảnh người dùng vừa chọn trong composer, đã đọc sẵn thành data URL. */
export interface ChatAttachment {
  name: string;
  mime: string;
  size: number;
  dataUrl: string;
}

/** Part của `content` theo đúng khuôn OpenAI mà server tách ra khi nhận. */
export type ChatContentPart =
  | { type: "text"; text: string }
  | { type: "image_url"; image_url: { url: string; name?: string } }
  | { type: "file"; file: { filename: string; file_data: string } };

export interface ChatMessage {
  role: "user" | "assistant" | "system";
  content: string | ChatContentPart[];
}

/** Trần phía client, khớp mặc định của server (ATTACHMENT_MAX_MB / _COUNT). */
export const ATTACHMENT_MAX_BYTES = 20 * 1024 * 1024;
export const ATTACHMENT_MAX_COUNT = 10;

export function readAttachment(file: File): Promise<ChatAttachment> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = () => reject(reader.error ?? new Error("Không đọc được file"));
    reader.onload = () =>
      resolve({
        name: file.name || "attachment",
        mime: file.type || "application/octet-stream",
        size: file.size,
        dataUrl: String(reader.result),
      });
    reader.readAsDataURL(file);
  });
}

/** Không có file thì giữ nguyên chuỗi — request gọn và giống hệt trước đây. */
export function chatContent(text: string, attachments: ChatAttachment[] = []): ChatMessage["content"] {
  if (!attachments.length) return text;
  const parts: ChatContentPart[] = text ? [{ type: "text", text }] : [];
  for (const item of attachments) {
    parts.push(
      item.mime.startsWith("image/")
        ? { type: "image_url", image_url: { url: item.dataUrl, name: item.name } }
        : { type: "file", file: { filename: item.name, file_data: item.dataUrl } },
    );
  }
  return parts;
}

export function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(bytes < 10240 ? 1 : 0)} KB`;
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

/** File đính kèm đã lưu cùng message. `preview_url` chỉ có ở bản optimistic
 * (vẽ trước khi server chốt); bản đã lưu thì tải qua `fetchAttachmentUrl`. */
export interface SessionAttachment {
  id: number;
  kind: "image" | "file" | "screenshot";
  name: string;
  mime: string;
  bytes: number;
  preview_url?: string;
}

/** Tải file đính kèm về object URL: `<img src>` không tự gửi được header
 * Authorization nên không trỏ thẳng vào endpoint. Người gọi tự revoke. */
export async function fetchAttachmentUrl(
  key: string,
  sessionId: string,
  attachmentId: number,
): Promise<string> {
  const base = await apiBase();
  const r = await fetch(
    `${base}/admin/sessions/${encodeURIComponent(sessionId)}/attachments/${attachmentId}`,
    { headers: headers(key) },
  );
  if (!r.ok) throw new Error(r.statusText);
  return URL.createObjectURL(await r.blob());
}

export interface RequestRecord {
  id: number;
  status: string;
  ttfb_ms: number | null;
  duration_ms: number | null;
  fallback_used: number;
  error_code: string | null;
  error_message: string | null;
  prompt_chars: number;
  completion_chars: number;
  /** Account/profile mà ĐÚNG request này đã chạy trên. Null khi provider không
   * phải browser recipe (Gemini, passthrough) hoặc khi agent fallback đã chạy
   * thay recipe. */
  account_id: number | null;
  account_label: string | null;
  account_host: string | null;
  profile_id: number | null;
  profile_name: string | null;
  /** Link hội thoại thật trên site nguồn — mở ra là thấy đúng lượt chat này. */
  conversation_url: string | null;
}

export interface SessionArtifact {
  id: number;
  idx: number;
  kind: string;
  language: string;
  title: string;
  body: string;
}

export interface SessionMessage {
  id: number;
  seq: number;
  role: "system" | "user" | "assistant" | "tool";
  content: string;
  content_markdown: string | null;
  content_html: string | null;
  reasoning: string | null;
  finish_reason: string | null;
  error: string | null;
  ttfb_ms: number | null;
  duration_ms: number | null;
  char_count: number;
  created_at: number;
  artifacts: SessionArtifact[];
  attachments: SessionAttachment[];
  request: RequestRecord | null;
}

export interface SessionSummary {
  id: string;
  title: string;
  kind: "chat" | "api" | "probe";
  model_public_id: string;
  recipe_slug: string | null;
  profile_name: string | null;
  account_label: string | null;
  account_host: string | null;
  account_id: number | null;
  profile_id: number | null;
  site_conversation_url: string | null;
  pinned: number;
  archived: number;
  message_count: number;
  total_chars: number;
  error_count: number;
  first_prompt: string | null;
  created_at: number;
  updated_at: number;
}

export interface SessionDetail extends SessionSummary {
  tags: string[];
  messages: SessionMessage[];
  automation?: { account_id: number | null; project_id: string | null; generation: number;
    successes: number; busy_operation: string | null } | null;
}

/** Account/profile mà server đã chọn cho một request — đọc từ header response,
 * có ngay từ byte đầu nên UI nói được "đang gửi tới đâu" trong lúc còn stream. */
export interface ChatTarget {
  sessionId: string;
  accountId: number | null;
  accountLabel: string;
  profileId: number | null;
  profileName: string;
  /** 'profile/host/account' — một dòng hiển thị sẵn. */
  label: string;
  /** Chỉ có ở phiên bền: lượt thành công đã đếm và context vừa được mở lại. */
  generation?: number | null;
  successfulRequests?: number | null;
  contextReset?: boolean;
}

function readTarget(r: Response): ChatTarget {
  const num = (name: string) => {
    const raw = r.headers.get(name);
    const value = raw ? Number(raw) : NaN;
    return Number.isFinite(value) ? value : null;
  };
  return {
    sessionId: r.headers.get("X-Chat2api-Session-Id") ?? "",
    accountId: num("X-Chat2api-Account-Id"),
    accountLabel: r.headers.get("X-Chat2api-Account-Label") ?? "",
    profileId: num("X-Chat2api-Profile-Id"),
    profileName: r.headers.get("X-Chat2api-Profile-Name") ?? "",
    label: r.headers.get("X-Chat2api-Target") ?? "",
    generation: num("X-Chat2api-Generation"),
    successfulRequests: num("X-Chat2api-Successful-Requests"),
    contextReset: r.headers.get("X-Chat2api-Context-Reset") === "true",
  };
}

/** Streams an SSE chat completion, invoking onDelta for each content chunk.
 * `messages` is the full conversation (real-chat semantics) sent as-is to
 * /v1/chat/completions.
 * `headed` asks the server to run the underlying browser recipe with a
 * visible Chromium window instead of headless (recipe providers only — the
 * server ignores it for non-browser providers like Gemini/OpenAI passthrough).
 * Throws when the server reports an error before or MID-stream (SSE error
 * payload) so callers can render the real message instead of a dead pipe. */
export interface DurableChatOptions {
  /** ID do client sinh; phải ổn định qua retry của cùng một lượt. */
  sessionId: string;
  /** ID tác vụ; gửi lại đúng ID + body sẽ nhận kết quả cũ, không gõ lại prompt. */
  requestId: string;
  projectId?: string;
  /** true = bật Thinking, false = tắt/Fast. Bỏ trống = mặc định của website. */
  thinking?: boolean;
  maxSessionRequests?: number;
  rolloverPolicy?: "stop" | "new_context";
}

export async function streamChat(
  key: string,
  model: string,
  messages: ChatMessage[],
  onDelta: (text: string) => void,
  signal?: AbortSignal,
  headed?: boolean,
  sessionId = "",
  onSessionId?: (sessionId: string) => void,
  accountId?: number,
  onTarget?: (target: ChatTarget) => void,
  durable?: DurableChatOptions,
): Promise<void> {
  const base = await apiBase();
  const payload: Record<string, unknown> = { model, stream: true, messages };
  if (durable) {
    payload.session_id = durable.sessionId;
    payload.request_id = durable.requestId;
    if (durable.projectId) payload.project_id = durable.projectId;
    if (durable.thinking !== undefined) payload.thinking = durable.thinking;
    if (durable.maxSessionRequests) payload.max_session_requests = durable.maxSessionRequests;
    if (durable.rolloverPolicy) payload.rollover_policy = durable.rolloverPolicy;
  }
  const r = await fetch(base + "/v1/chat/completions", {
    method: "POST",
    headers: headers(key, headed, durable?.sessionId || sessionId, accountId),
    signal,
    body: JSON.stringify(payload),
  });
  if (!r.ok || !r.body) {
    const data = await r.json().catch(() => ({}));
    throw new Error(data?.error?.message || r.statusText);
  }
  const target = readTarget(r);
  if (target.sessionId && onSessionId) onSessionId(target.sessionId);
  if (onTarget) onTarget(target);
  const reader = r.body.getReader();
  const dec = new TextDecoder();
  let buf = "";
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buf += dec.decode(value, { stream: true });
    let idx: number;
    while ((idx = buf.indexOf("\n")) >= 0) {
      const line = buf.slice(0, idx).trim();
      buf = buf.slice(idx + 1);
      if (!line.startsWith("data: ")) continue;
      const payload = line.slice(6);
      if (payload === "[DONE]") continue;
      const parsed = JSON.parse(payload);
      // Lỗi nổ giữa stream được server bọc trong SSE event thay vì cắt
      // kết nối — surface đúng thông điệp (timeout, hết lượt thử...).
      if (parsed.error) throw new Error(parsed.error.message || String(parsed.error));
      const delta = parsed.choices?.[0]?.delta?.content ?? "";
      if (delta) onDelta(delta);
    }
  }
}

/** Model thật của một account, đọc từ capability cache của server. */
export async function refreshAccountModels(
  key: string,
  accountId: number,
  model: string,
  headed = false,
): Promise<{ account_id: number; state: string; checked_at: number | null; data: { id: string; label?: string }[] }> {
  const base = await apiBase();
  const r = await fetch(
    base + `/v1/accounts/${accountId}/models?model=${encodeURIComponent(model)}&refresh_now=true`,
    { headers: headers(key, headed) },
  );
  return asJson(r);
}

export interface AccountCapability {
  state: "supported" | "unsupported" | "unknown";
  checked_at: number | null;
  details?: unknown;
}

/** Trạng thái đã kiểm chứng theo account: models / thinking / projects / images. */
export async function fetchAccountCapabilities(
  key: string,
  accountId: number,
  recipeSlug: string,
): Promise<Record<"models" | "thinking" | "projects" | "images", AccountCapability>> {
  const base = await apiBase();
  const r = await fetch(
    base + `/v1/accounts/${accountId}/capabilities?recipe_slug=${encodeURIComponent(recipeSlug)}`,
    { headers: headers(key) },
  );
  return asJson(r);
}

/** Project thật trên website, đã nhập về DB local của chat2api. */
export interface ProjectSummary {
  id: string;
  recipe_slug: string;
  active_account_id: number;
  title: string;
  state: string;
  updated_at: number;
  remote_url: string | null;
  instructions: string;
  source_complete: number;
  copy_state: string;
  files: { name: string; mime: string }[];
}

export interface ProjectFileInput {
  name: string;
  mime: string;
  /** base64 thuần, không kèm tiền tố data:. */
  data: string;
}

/** Liệt kê project trên account. Server mở browser nên có thể mất vài giây. */
export async function fetchProjects(
  key: string,
  model: string,
  accountId: number,
  headed = false,
): Promise<ProjectSummary[]> {
  const base = await apiBase();
  const r = await fetch(
    base + `/v1/projects?model=${encodeURIComponent(model)}&account_id=${accountId}`,
    { headers: headers(key, headed) },
  );
  const data = await asJson(r);
  return data.data ?? [];
}

export async function createProject(
  key: string,
  body: {
    id: string;
    model: string;
    account_id: number;
    title: string;
    instructions: string;
    files: ProjectFileInput[];
  },
  headed = false,
): Promise<ProjectSummary> {
  const base = await apiBase();
  const r = await fetch(base + "/v1/projects", {
    method: "POST",
    headers: headers(key, headed),
    body: JSON.stringify(body),
  });
  return asJson(r);
}

export async function deleteProject(
  key: string,
  projectId: string,
  model: string,
  headed = false,
): Promise<void> {
  const base = await apiBase();
  const r = await fetch(
    base + `/v1/projects/${encodeURIComponent(projectId)}?model=${encodeURIComponent(model)}`,
    { method: "DELETE", headers: headers(key, headed) },
  );
  await asJson(r);
}

/** Một ô trong ma trận profile × domain × account của bàn test.
 * `models` là các model public id chạy được account này (rỗng ⇒ chưa có recipe
 * nào phục vụ domain đó, chọn cũng không gửi được). */
export interface TestTarget {
  account_id: number;
  label: string;
  host: string;
  domain: string;
  status: string;
  profile_id: number;
  profile_name: string;
  profile_headless: boolean;
  profile_open: boolean;
  profile_tabs: number;
  profile_max_tabs: number;
  recipes: string[];
  models: string[];
  ready: boolean;
  /** Request đang chạy trên account này ngay lúc này. */
  busy: number;
}

export interface TestTargetList {
  targets: TestTarget[];
  /** Trần số profile Chromium mở cùng lúc (POOL_MAX_PROFILES). */
  max_profiles: number;
  /** Trần số tab trong MỘT profile (PROFILE_MAX_TABS). */
  max_tabs: number;
  profile_mode: "storage_state" | "profile";
  open_profiles: string[];
  persisted: boolean;
}

/** Ma trận target đã ghép sẵn account ↔ recipe ở server, nên desktop không
 * phải tự đoán domain nào khớp model nào. */
export async function fetchTestTargets(key: string, site = ""): Promise<TestTargetList> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/automation-targets" + (site ? "?site=" + encodeURIComponent(site) : ""), { headers: headers(key) });
  return asJson(r);
}

/** Mở đúng tab headed mà request chat có target sẽ dùng lại. Bỏ trống `model`
 * để server tự chọn recipe đầu tiên phục vụ domain của account. */
export async function openTestTarget(
  key: string,
  model: string,
  accountId: number,
): Promise<{
  ok: true; profile: string; account: string; domain: string;
  url: string; model: string; recipe: string;
}> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/automation-targets/open", {
    method: "POST",
    headers: headers(key),
    body: JSON.stringify({ model, account_id: accountId }),
  });
  return asJson(r);
}

/** Mở lại hội thoại của một session trong ĐÚNG profile đã chạy nó. Dán link vào
 * browser thường chỉ thấy trang đăng nhập — chỉ profile đó mới có phiên. */
export async function openSessionConversation(
  key: string,
  sessionId: string,
): Promise<{ ok: true; profile: string; url: string }> {
  const base = await apiBase();
  const r = await fetch(
    base + "/admin/sessions/" + encodeURIComponent(sessionId) + "/open",
    { method: "POST", headers: headers(key) },
  );
  return asJson(r);
}

export async function fetchRecipes(key: string): Promise<RecipeInfo[]> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/automations", { headers: headers(key) });
  return asJson(r);
}

export async function reloadRecipe(key: string, slug: string): Promise<void> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/automations/" + encodeURIComponent(slug) + "/reload", {
    method: "POST",
    headers: headers(key),
  });
  await asJson(r);
}

export async function closeRecipeBrowser(key: string, slug: string): Promise<number> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/automations/" + encodeURIComponent(slug) + "/browser/close", {
    method: "POST",
    headers: headers(key),
  });
  const data = await asJson(r);
  return data.closed ?? 0;
}

export async function deleteRecipe(key: string, slug: string): Promise<void> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/automations/" + encodeURIComponent(slug), {
    method: "DELETE",
    headers: headers(key),
  });
  await asJson(r);
}

export async function renameRecipe(
  key: string,
  slug: string,
  newSlug: string,
): Promise<{ ok: true; slug: string }> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/automations/" + encodeURIComponent(slug), {
    method: "PATCH",
    headers: headers(key),
    body: JSON.stringify({ slug: newSlug }),
  });
  return asJson(r);
}

/** Đúng khung recipe.yaml mà form thủ công (`ManualRecipePanel`) tự khai —
 * không qua analyzer AI, dùng khi site quá lạ hoặc AI đoán sai selector. */
export interface ManualRecipeSpec {
  slug: string;
  url: string;
  prompt: {
    input_selector: string;
    input_mode: "fill" | "type";
    submit: string; // "Enter" hoặc "click:<css selector>"
    /** `input[type=file]` hoặc nút mở hộp chọn file; null = gỡ khỏi recipe. */
    attach_selector?: string | null;
  };
  response: {
    last_message_selector: string;
    done_signal: {
      type: "stable_text" | "selector_appear" | "selector_disappear" | "copy_button";
      selector?: string;
      quiet_ms?: number;
      timeout_ms?: number;
      scope?: "after" | "inside" | "page";
      use_copy_result?: boolean;
      exclude?: string;
      fallback_quiet_ms?: number;
    };
  };
  models: { id: string; action?: string; value?: string }[];
  flows?: Record<string, { selector?: string; action?: string; [k:string]: unknown }>;
  mode?: { selector?: string; model_action?: string; image_action?: string; chat_action?: string };
  new_chat?: { url?: string; selector?: string } | null;
  timing?: { ready_delay_ms?: number; input_delay_ms?: number; ready_timeout_ms?: number } | null;
  login?: {
    strategy?: "round_robin" | "fill_first";
    quota?: number;
    storage_state?: string;
    accounts?: { name: string; storage_state: string }[];
  } | null;
  keep_context: boolean;
  anon_trial_limit?: number | null;
}

export async function createRecipe(
  key: string,
  spec: ManualRecipeSpec,
): Promise<{ ok: true; slug: string }> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/automations", {
    method: "POST",
    headers: headers(key),
    body: JSON.stringify(spec),
  });
  return asJson(r);
}

export interface DiscoveredRecipeModel {
  id: string;
  label: string;
  action: string;
  value?: string;
}

/** Phân tích URL bằng AI và trả về recipe chưa lưu — dùng để auto-fill form. */
export async function analyzeRecipeDraft(
  key: string,
  url: string,
  opts: { headed?: boolean; profileId?: number | null } = {},
): Promise<{ status: string; recipe?: Record<string, unknown>; notes?: string; log?: string[]; hint?: string; slug?: string }> {
  const base = await apiBase();
  const body: Record<string, unknown> = { url, headed: !!opts.headed };
  if (opts.profileId != null) body.profile_id = opts.profileId;
  const r = await fetch(base + "/admin/automations/analyze", {
    method: "POST",
    headers: headers(key),
    body: JSON.stringify(body),
  });
  return asJson(r);
}

/** Mở URL và dò model control khi người dùng chủ động yêu cầu. */
export async function discoverRecipeModels(
  key: string,
  url: string,
  headed = false,
): Promise<{ models: DiscoveredRecipeModel[]; method?: "dom" | "agent" }> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/automations/discover-models", {
    method: "POST",
    headers: headers(key),
    body: JSON.stringify({ url, headed }),
  });
  return asJson(r);
}

/** recipe.yaml nguyên văn + bản đã parse. `data` là null khi file hỏng cú
 * pháp — lúc đó chỉ tab YAML sửa được, và `parse_error` nói hỏng ở đâu. */
export interface RecipeSource {
  read_only?: boolean;
  slug: string;
  yaml: string;
  data: Record<string, unknown> | null;
  parse_error: string | null;
}

export async function fetchRecipeSource(key: string, slug: string): Promise<RecipeSource> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/automations/" + encodeURIComponent(slug) + "/source", {
    headers: headers(key),
  });
  return asJson(r);
}

/** Một bản sửa recipe đã có, theo đúng hai đường server nhận:
 * `yaml` = toàn văn file (giữ được mọi khóa), `patch` = mảnh do biểu mẫu dựng
 * (server deep-merge, `null` nghĩa là xóa khóa). Chỉ gửi MỘT trong hai. */
export type RecipeEdit = { yaml: string } | { patch: Record<string, unknown> };

export async function updateRecipe(
  key: string,
  slug: string,
  edit: RecipeEdit,
): Promise<{ ok: true; slug: string }> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/automations/" + encodeURIComponent(slug), {
    method: "PUT",
    headers: headers(key),
    body: JSON.stringify(edit),
  });
  return asJson(r);
}

/** Bản sửa sau khi áp, chưa ghi đĩa. Là cầu nối duy nhất giữa tab biểu mẫu
 * và tab YAML của màn sửa — client không có bộ parse/serialize YAML. */
export async function previewRecipeEdit(
  key: string,
  slug: string,
  edit: RecipeEdit,
): Promise<{ slug: string; yaml: string; data: Record<string, unknown> }> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/automations/" + encodeURIComponent(slug) + "/preview", {
    method: "POST",
    headers: headers(key),
    body: JSON.stringify(edit),
  });
  return asJson(r);
}

/** Một bước trong báo cáo chạy thử. Khớp `chat2api/trial.py`. */
export interface TrialStep {
  label: string;
  selector: string;
  /** ok = khớp đúng 1 · warn = khớp nhiều, mơ hồ · fail = 0 khớp/sai cú pháp · skip = không khai báo */
  status: "ok" | "warn" | "fail" | "skip";
  matches: number | null;
  detail: string;
}

export interface TrialResult {
  ok: boolean;
  flow?: FlowKind;
  reply: string;
  steps?: TrialStep[];
  /** Thời gian của riêng lượt thử, không tính mở/đóng browser. */
  ms?: number;
  /** Số ảnh/video nhận được (flow image/video). */
  media?: number;
  error?: string;
}

/** Tuỳ chọn cho một lượt chạy thử. `flow` mặc định là `text` ở server. */
export interface TrialOptions {
  headed?: boolean;
  flow?: FlowKind;
  /** Prompt riêng; để trống thì server dùng mặc định theo flow. */
  testPrompt?: string;
  /** Model đem ra thử (`id` trần hoặc `slug/id`). Để trống = model đầu tiên
   * phục vụ flow — chỉ đủ khi recipe có đúng một model cho flow đó. */
  model?: string;
}

function trialBody(opts: TrialOptions = {}) {
  return {
    headed: opts.headed ?? false,
    flow: opts.flow ?? "text",
    // Server đặt tên `test_prompt` chứ không phải `prompt` — `prompt` đã là
    // khối cấu hình ô nhập của chính recipe.
    test_prompt: opts.testPrompt || null,
    model: opts.model || null,
  };
}

/** Chạy thử bản đang sửa mà chưa ghi đè recipe đang chạy. */
export async function testRecipeEdit(
  key: string,
  slug: string,
  edit: RecipeEdit,
  opts: TrialOptions = {},
): Promise<TrialResult> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/automations/" + encodeURIComponent(slug) + "/test", {
    method: "POST",
    headers: headers(key),
    body: JSON.stringify({ ...edit, ...trialBody(opts) }),
  });
  return asJson(r);
}

/** Gửi thử một prompt qua recipe CHƯA lưu — cho biết selector nào sai trước
 * khi bấm tạo (form thủ công không có bước AI tự sửa). */
export async function testRecipe(
  key: string,
  spec: ManualRecipeSpec,
  opts: TrialOptions = {},
): Promise<TrialResult> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/automations/test", {
    method: "POST",
    headers: headers(key),
    body: JSON.stringify({ ...spec, ...trialBody(opts) }),
  });
  return asJson(r);
}

/** `profileId` bắt buộc: login trong lúc tích hợp (nếu site cần) gắn thẳng
 * vào profile này thay vì rơi vào một profile tự sinh sau khi restart. */
export async function startIntegration(
  key: string,
  url: string,
  profileId: number,
  headed = false,
): Promise<{ job_id: string }> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/automation-jobs/integrate", {
    method: "POST",
    headers: headers(key),
    body: JSON.stringify({ url, headed, profile_id: profileId }),
  });
  return asJson(r);
}

export async function fetchJob(key: string, jobId: string, signal?: AbortSignal): Promise<JobStatus> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/automation-jobs/integrate/" + encodeURIComponent(jobId), {
    headers: headers(key),
    signal,
  });
  return asJson(r);
}

export async function jobAction(
  key: string,
  jobId: string,
  action: "login-complete" | "cancel",
): Promise<JobStatus> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/automation-jobs/integrate/" + encodeURIComponent(jobId) + "/" + action, {
    method: "POST",
    headers: headers(key),
  });
  return asJson(r);
}

export async function startRecord(
  key: string,
  url: string,
  profileId: number,
  slug?: string,
): Promise<{ job_id: string }> {
  const base = await apiBase();
  const body: Record<string, unknown> = { url, profile_id: profileId };
  if (slug) body.slug = slug;
  const r = await fetch(base + "/admin/automation-jobs/record", {
    method: "POST",
    headers: headers(key),
    body: JSON.stringify(body),
  });
  return asJson(r);
}

/** Mở đoạn ghi cho `flow`, hoặc đóng đoạn đang mở khi `flow` là null. */
export async function setRecordSegment(
  key: string,
  jobId: string,
  flow: FlowKind | null,
): Promise<JobStatus> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/automation-jobs/record/" + encodeURIComponent(jobId) + "/segment", {
    method: "POST",
    headers: headers(key),
    body: JSON.stringify(flow ? { action: "start", flow } : { action: "stop" }),
  });
  return asJson(r);
}

export async function finishRecord(key: string, jobId: string, analyze = false): Promise<JobStatus> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/automation-jobs/record/" + encodeURIComponent(jobId) + "/finish?analyze=" + analyze, {
    method: "POST",
    headers: headers(key),
  });
  return asJson(r);
}

export async function fetchTrace(
  key: string,
  jobId: string,
  format: "json" | "md" = "json",
): Promise<string | any> {
  const base = await apiBase();
  // Trace downloads use the automation job namespace (extension or format query).
  const suffix = format === "md" ? ".md" : ".json";
  const urls = [
    base + "/admin/automation-jobs/record/" + encodeURIComponent(jobId) + "/trace" + suffix,
    base + "/admin/automation-jobs/record/" + encodeURIComponent(jobId) + "/trace?format=" + format,
  ];
  let lastErr: string | null = null;
  for (const url of urls) {
    const r = await fetch(url, { headers: headers(key) });
    if (r.ok) return format === "json" ? r.json() : r.text();
    const body = await r.json().catch(() => ({}));
    lastErr = body?.error?.message || r.statusText;
    if (r.status !== 404) break;
  }
  throw new Error(lastErr || "Trace not found");
}

export async function fetchTraces(key: string): Promise<{ traces: { name: string; size?: number; mtime?: number }[]; count: number }> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/automation-traces", { headers: headers(key) });
  return asJson(r);
}

export function traceDownloadUrl(jobId: string, format: "json" | "md" = "json"): string {
  // Dùng cho <a href> / nút Tải trace (desktop mở qua apiBase + auth header)
  return "/admin/automation-jobs/record/" + encodeURIComponent(jobId) + "/trace." + format;
}

export async function startPicker(key: string, profileId: number, url = ""): Promise<{ picker_id: string; profile: string; url: string }> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/picker/start", { method: "POST", headers: headers(key), body: JSON.stringify({ profile_id: profileId, url }) });
  return asJson(r);
}
export async function stopPicker(key: string, pickerId: string): Promise<void> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/picker/" + encodeURIComponent(pickerId) + "/stop", { method: "POST", headers: headers(key) });
  await asJson(r);
}
export async function countPickerSelector(key: string, pickerId: string, selector: string): Promise<{ selector: string; count: number; unique: boolean }> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/picker/" + encodeURIComponent(pickerId) + "/count", { method: "POST", headers: headers(key), body: JSON.stringify({ selector }) });
  return asJson(r);
}
export async function capturePicker(key: string, pickerId: string): Promise<{ selector: string; best: string; locator: string; candidates: { sel: string; kind: string; unique: boolean; count: number }[]; attributes: Record<string,string>; frame?: { chain: string[]; url: string }; shadow?: { hostSelector: string | null; depth: number; mode: string | null; closed: boolean }; warning?: string }> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/picker/" + encodeURIComponent(pickerId) + "/capture", { method: "POST", headers: headers(key) });
  return asJson(r);
}

/** Phân tích lại recipe đã có bằng AI — giữ nguyên slug, ghi đè YAML. */
export async function reanalyzeRecipe(
  key: string,
  slug: string,
  opts: { url?: string; headed?: boolean; profile_id?: number | null } = {},
): Promise<{ job_id: string; slug: string; url: string }> {
  const base = await apiBase();
  const body: Record<string, unknown> = { headed: !!opts.headed };
  if (opts.url) body.url = opts.url;
  if (opts.profile_id != null) body.profile_id = opts.profile_id;
  const r = await fetch(base + "/admin/automations/" + encodeURIComponent(slug) + "/reanalyze", {
    method: "POST",
    headers: headers(key),
    body: JSON.stringify(body),
  });
  return asJson(r);
}

/** Opens a Chromium window (on the machine running the chat2api server) for
 * the given recipe's URL so the user can log in and register a new account. */
export async function startAccountLogin(key: string, slug: string): Promise<{ session_id: string }> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/automations/" + encodeURIComponent(slug) + "/accounts", {
    method: "POST",
    headers: headers(key),
  });
  return asJson(r);
}

export async function completeAccountLogin(
  key: string,
  slug: string,
  sessionId: string,
  name: string,
): Promise<{ ok: true; slug: string; account: string }> {
  const base = await apiBase();
  const r = await fetch(
    base + "/admin/automations/" + encodeURIComponent(slug) + "/accounts/" + encodeURIComponent(sessionId) + "/complete",
    { method: "POST", headers: headers(key), body: JSON.stringify({ name }) },
  );
  return asJson(r);
}

export async function cancelAccountLogin(key: string, slug: string, sessionId: string): Promise<void> {
  const base = await apiBase();
  await fetch(
    base + "/admin/automations/" + encodeURIComponent(slug) + "/accounts/" + encodeURIComponent(sessionId) + "/cancel",
    { method: "POST", headers: headers(key) },
  );
}

/** Re-opens a Chromium window preloaded with an already-saved account's
 * profile (its storage_state) instead of a blank one — for re-login when a
 * saved session has expired. Save the result via completeAccountLogin with
 * the same account name to overwrite its storage_state in place. */
export async function reopenAccountLogin(
  key: string,
  slug: string,
  name: string,
): Promise<{ session_id: string; name: string }> {
  const base = await apiBase();
  const r = await fetch(
    base + "/admin/automations/" + encodeURIComponent(slug) + "/accounts/" + encodeURIComponent(name) + "/reopen",
    { method: "POST", headers: headers(key) },
  );
  return asJson(r);
}

/** Every domain that has saved accounts, plus which recipes use each domain. */
export async function fetchAccounts(key: string): Promise<DomainAccounts[]> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/accounts", { headers: headers(key) });
  return asJson(r);
}

/** Opens a Chromium window for a domain (not tied to any recipe). Pass `name`
 * to preload an existing account's profile for re-login. */
export async function startDomainLogin(
  key: string,
  domain: string,
  url = "",
  name = "",
): Promise<{ session_id: string; domain: string }> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/accounts/login", {
    method: "POST",
    headers: headers(key),
    body: JSON.stringify({ domain, url, name }),
  });
  return asJson(r);
}

/** Lưu phiên đăng nhập. `domain` rỗng là hợp lệ: server đọc cookie của
 * context rồi tự suy ra domain. `suggested` là những domain khác cùng phiên
 * còn đăng nhập mà chưa có account nào. */
export async function completeDomainLogin(
  key: string,
  sessionId: string,
  domain: string,
  name: string,
): Promise<{ ok: true; domain: string; name: string; suggested: string[] }> {
  const base = await apiBase();
  const r = await fetch(
    base + "/admin/accounts/login/" + encodeURIComponent(sessionId) + "/complete",
    { method: "POST", headers: headers(key), body: JSON.stringify({ domain, name }) },
  );
  return asJson(r);
}

export async function reopenDomainAccount(
  key: string,
  domain: string,
  name: string,
): Promise<{ session_id: string; domain: string; name: string }> {
  const base = await apiBase();
  const r = await fetch(
    base + "/admin/accounts/" + encodeURIComponent(domain) + "/" + encodeURIComponent(name) + "/reopen",
    { method: "POST", headers: headers(key) },
  );
  return asJson(r);
}

export async function deleteDomainAccount(key: string, domain: string, name: string): Promise<void> {
  const base = await apiBase();
  const r = await fetch(
    base + "/admin/accounts/" + encodeURIComponent(domain) + "/" + encodeURIComponent(name),
    { method: "DELETE", headers: headers(key) },
  );
  await asJson(r);
}

export async function fetchSettings(
  key: string,
): Promise<{ fields: SettingField[]; env_path: string; persisted: boolean }> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/settings", { headers: headers(key) });
  return asJson(r);
}

export async function saveSettings(
  key: string,
  values: Record<string, string>,
): Promise<{ saved: string[]; needs_restart: string[]; shadowed: string[] }> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/settings", {
    method: "PUT",
    headers: headers(key),
    body: JSON.stringify({ values }),
  });
  return asJson(r);
}

export type TailscaleStatus = {
  installed: boolean;
  running: boolean;
  state: string;
  port: number;
  /** Forwarder TCP của cổng này đang bật. */
  open: boolean;
  target: string;
  ips: string[];
  dns_name: string;
  /** Base URL mà máy khác trong tailnet dùng được khi `open`. */
  urls: string[];
  error: string;
  /** false ⇒ server không đòi key: mở ra tailnet là mở luôn /admin. */
  auth_enforced: boolean;
};

export async function fetchTailscale(key: string): Promise<TailscaleStatus> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/tailscale", { headers: headers(key) });
  return asJson(r);
}

/** Bật/tắt `tailscale serve --tcp` cho cổng server đang nghe. */
export async function setTailscaleTcp(key: string, open: boolean): Promise<TailscaleStatus> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/tailscale", {
    method: open ? "POST" : "DELETE",
    headers: headers(key),
  });
  return asJson(r);
}

export async function fetchApiKeys(key: string): Promise<ApiKeyList> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/api-keys", { headers: headers(key) });
  return asJson(r);
}

/** Tạo key mới. `key` trong kết quả là key thô — server không lưu nó, chỉ lưu
 * sha256, nên đây là lần duy nhất đọc được. */
export async function createApiKey(
  key: string,
  label: string,
  scopes?: string,
): Promise<ApiKeyInfo & { key: string }> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/api-keys", {
    method: "POST",
    headers: headers(key),
    body: JSON.stringify({ label, scopes: scopes ?? null }),
  });
  return asJson(r);
}

/** `purge` xoá hẳn hàng; mặc định chỉ thu hồi để request_log còn truy ngược được. */
export async function deleteApiKey(
  key: string,
  id: number,
  purge = false,
): Promise<void> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/api-keys/" + id + "?purge=" + purge, {
    method: "DELETE",
    headers: headers(key),
  });
  await asJson(r);
}

export async function fetchOverview(key: string): Promise<Overview> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/overview", { headers: headers(key) });
  return asJson(r);
}

/** Polls the server-wide activity log (requests, integrate/login/account
 * events, errors) — distinct from a single Integrate job's `log`. Pass the
 * last received entry's `id` as `after` to fetch only new lines. */
export async function fetchLogs(key: string, after = 0): Promise<LogEntry[]> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/logs?after=" + after, { headers: headers(key) });
  const data = await asJson(r);
  return data.entries as LogEntry[];
}

export interface ProfileAccount {
  id: number;
  label: string;
  host: string;
  status: string;
  disabled: number;
}

export interface ProfileInfo {
  id: number;
  name: string;
  user_data_dir: string;
  headless: number;
  max_tabs: number;
  /** fetcher | stealthy | dynamic */
  scrapling_mode: string;
  is_default: number;
  domains: number;
  locked: boolean;
  open: boolean;
  tabs: number;
  notes: string;
  last_used_at: number | null;
  accounts: ProfileAccount[];
}

export interface ProfileList {
  profiles: ProfileInfo[];
  mode: "storage_state" | "profile";
  profiles_dir: string;
  max_profiles: number;
  /** false khi kho SQLite chưa mở — profile là hàng DB nên lúc đó không có gì. */
  persisted: boolean;
}

/** Các cột người dùng sửa được từ UI (tên profile là thư mục Chromium, không đổi). */
export interface ProfileValues {
  scrapling_mode?: string;
  headless?: boolean;
  max_tabs?: number;
  proxy?: string;
  user_agent?: string;
  locale?: string;
  timezone?: string;
  viewport?: string;
  notes?: string;
  is_default?: boolean;
}

export interface DomainInfo {
  host: string;
  accounts: number;
  recipes: string[];
  login_url?: string;
}

export async function fetchProfiles(key: string): Promise<ProfileList> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/profiles", { headers: headers(key) });
  return asJson(r);
}

export async function createProfile(
  key: string,
  name: string,
  values: ProfileValues = {},
): Promise<ProfileInfo> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/profiles", {
    method: "POST",
    headers: headers(key),
    body: JSON.stringify({ name, ...values }),
  });
  return asJson(r);
}

export async function updateProfile(
  key: string,
  ident: string | number,
  values: ProfileValues,
): Promise<ProfileInfo> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/profiles/" + encodeURIComponent(String(ident)), {
    method: "PATCH",
    headers: headers(key),
    body: JSON.stringify(values),
  });
  return asJson(r);
}

/** Nhân bản profile: copy thư mục Chromium (mọi đăng nhập) + account đã khai
 * báo sang một profile mới. `values` ghi đè cột nào muốn khác nguồn — thường
 * chỉ là `scrapling_mode`. Server trả 409 khi profile nguồn đang mở. */
export async function cloneProfile(
  key: string,
  ident: string | number,
  name: string,
  values: ProfileValues = {},
): Promise<ProfileInfo> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/profiles/" + encodeURIComponent(String(ident)) + "/clone", {
    method: "POST",
    headers: headers(key),
    body: JSON.stringify({ name, ...values }),
  });
  return asJson(r);
}

/** Gói profile mang sang máy khác: cấu hình + account + đăng nhập (cookie đã
 * giải mã, localStorage, IndexedDB). Copy thư mục Chromium thì không dùng được
 * ở máy khác vì cookie bị mã hoá theo máy. File này mở được mọi tài khoản bên
 * trong — coi nó như mật khẩu. */
export interface ProfileBundle {
  format: string;
  version: number;
  profile: { name: string } & Record<string, unknown>;
  accounts: { host: string; label: string }[];
  storage_state: { cookies?: unknown[]; origins?: unknown[] } | null;
}

export interface RemoteProfile {
  name: string;
  scrapling_mode: string;
  accounts: { host: string; label: string }[];
}

export type ImportedProfile = ProfileInfo & {
  imported: { accounts: number; cookies: number; origins: number };
};

/** Server mở profile ẩn (nếu chưa mở) để đọc đăng nhập, nên có thể mất vài giây. */
export async function exportProfile(key: string, ident: string | number): Promise<ProfileBundle> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/profiles/" + encodeURIComponent(String(ident)) + "/export", {
    method: "POST",
    headers: headers(key),
  });
  return asJson(r);
}

/** Nhập từ file đã xuất (`bundle`) hoặc để server kéo thẳng từ chat2api ở máy
 * khác (`remote`). `name` bỏ trống thì giữ tên gốc; trùng tên server trả 400. */
export async function importProfile(
  key: string,
  source: { bundle: ProfileBundle } | { remote: { url: string; apiKey: string; profile: string } },
  name = "",
): Promise<ImportedProfile> {
  const base = await apiBase();
  const body: Record<string, unknown> = name ? { name } : {};
  if ("bundle" in source) body.bundle = source.bundle;
  else Object.assign(body, { remote_url: source.remote.url, remote_api_key: source.remote.apiKey, remote_profile: source.remote.profile });
  const r = await fetch(base + "/admin/profiles/import", {
    method: "POST",
    headers: headers(key),
    body: JSON.stringify(body),
  });
  return asJson(r);
}

/** Danh sách profile ở một chat2api khác. Gọi qua server của máy này chứ không
 * fetch thẳng: CSP của app chỉ cho nối tới localhost. */
export async function fetchRemoteProfiles(key: string, url: string, remoteKey: string): Promise<RemoteProfile[]> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/profiles/remote-list", {
    method: "POST",
    headers: headers(key),
    body: JSON.stringify({ remote_url: url, remote_api_key: remoteKey }),
  });
  return (await asJson(r)).profiles;
}

/** Xoá profile. Server từ chối (409) khi còn recipe dựa vào nó. `purge` xoá
 * luôn thư mục Chromium — mọi đăng nhập trong profile mất theo. */
export async function deleteProfile(
  key: string,
  ident: string | number,
  purge = false,
): Promise<void> {
  const base = await apiBase();
  const r = await fetch(
    base + "/admin/profiles/" + encodeURIComponent(String(ident)) + "?purge=" + purge,
    { method: "DELETE", headers: headers(key) },
  );
  await asJson(r);
}

/** Mở cửa sổ profile trên máy chạy server để đăng nhập tay. `headless: true`
 * trong kết quả nghĩa là profile đã chạy nền từ trước nên không có cửa sổ nào
 * hiện ra — phải đóng profile rồi mở lại mới thấy. */
export async function openProfile(
  key: string,
  ident: string | number,
  url = "",
  tabKey = "",
): Promise<{ profile: string; headless: boolean }> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/profiles/" + encodeURIComponent(String(ident)) + "/open", {
    method: "POST",
    headers: headers(key),
    body: JSON.stringify({ url, tab_key: tabKey }),
  });
  return asJson(r);
}

/** Quét cookie của profile đang mở: domain nào còn đăng nhập mà chưa khai báo. */
export async function detectProfileDomains(
  key: string,
  ident: string | number,
): Promise<{ profile: string; known: string[]; suggested: string[] }> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/profiles/" + encodeURIComponent(String(ident)) + "/detect", {
    method: "POST",
    headers: headers(key),
  });
  return asJson(r);
}

/** Ghi nhận "profile này đã đăng nhập domain kia" (tạo domain nếu chưa có). */
export async function addProfileAccount(
  key: string,
  ident: string | number,
  domain: string,
  label: string,
): Promise<{ ok: true; account: ProfileAccount }> {
  const base = await apiBase();
  const r = await fetch(
    base + "/admin/profiles/" + encodeURIComponent(String(ident)) + "/accounts",
    { method: "POST", headers: headers(key), body: JSON.stringify({ domain, label }) },
  );
  return asJson(r);
}

export async function removeProfileAccount(key: string, ident: string | number, accountId: number): Promise<void> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/profiles/" + encodeURIComponent(String(ident)) + "/accounts/" + accountId, { method: "DELETE", headers: headers(key) });
  await asJson(r);
}

export async function removeDomainProfile(key: string, host: string, ident: string | number): Promise<void> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/domains/" + encodeURIComponent(host) + "/profiles/" + encodeURIComponent(String(ident)), { method: "DELETE", headers: headers(key) });
  await asJson(r);
}

/** Xoá domain không có recipe, cùng account và state đăng nhập đã lưu của nó. */
export async function deleteDomain(key: string, host: string): Promise<void> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/domains/" + encodeURIComponent(host), { method: "DELETE", headers: headers(key) });
  await asJson(r);
}

/** Mọi domain đã biết (DB + đĩa + recipe) — gợi ý cho ô Domain của dialog. */
export async function fetchDomains(key: string): Promise<DomainInfo[]> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/domains", { headers: headers(key) });
  const data = await asJson(r);
  return data.domains as DomainInfo[];
}

/** Đặt URL trang đăng nhập tùy chỉnh cho domain (truy cập trực tiếp khi login Google/site). */
export async function updateDomain(key: string, host: string, loginUrl: string): Promise<void> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/domains/" + encodeURIComponent(host), {
    method: "PATCH",
    headers: headers(key),
    body: JSON.stringify({ login_url: loginUrl }),
  });
  await asJson(r);
}

/** Account đang bị khóa tạm vì dính limit của site (theo từng recipe).
 * `account_key` là `db:<id>` (profile account) hoặc `file:<domain>/<name>`. */
export interface AccountCooldown {
  recipe_slug: string;
  account_key: string;
  until_ms: number;
  retry_after: number;
  reason: string;
  conversation_url?: string;
  updated_at: number;
}

export async function fetchAccountCooldowns(key: string, recipe = ""): Promise<AccountCooldown[]> {
  const base = await apiBase();
  const q = recipe ? "?recipe=" + encodeURIComponent(recipe) : "";
  const r = await fetch(base + "/admin/account-cooldowns" + q, { headers: headers(key) });
  const data = await asJson(r);
  return (data.cooldowns ?? []) as AccountCooldown[];
}

/** Mở khóa ngay một account (không chờ hết cooldown). */
export async function clearAccountCooldown(
  key: string,
  recipe_slug: string,
  account_key: string,
): Promise<void> {
  const base = await apiBase();
  const q =
    "?recipe_slug=" + encodeURIComponent(recipe_slug) +
    "&account_key=" + encodeURIComponent(account_key);
  const r = await fetch(base + "/admin/account-cooldowns" + q, {
    method: "DELETE",
    headers: headers(key),
  });
  await asJson(r);
}

export async function closeProfile(key: string, name: string): Promise<void> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/profiles/" + encodeURIComponent(name) + "/close", {
    method: "POST",
    headers: headers(key),
  });
  await asJson(r);
}

export interface ComboMember {
  model_id: string;
  weight: number;
  priority: number;
}

export interface ComboInfo {
  id: number;
  slug: string;
  model_id: string;
  display_name: string;
  strategy: string;
  description: string;
  enabled: boolean;
  save_history: boolean;
  created_at: number;
  updated_at: number;
  members: ComboMember[];
}

export async function fetchCombos(key: string): Promise<ComboInfo[]> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/combos", { headers: headers(key) });
  return asJson(r);
}

export async function fetchCombo(key: string, slug: string): Promise<ComboInfo> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/combos/" + encodeURIComponent(slug), { headers: headers(key) });
  return asJson(r);
}

export async function createCombo(
  key: string,
  data: { slug: string; display_name?: string; strategy: string; description?: string; enabled?: boolean; save_history?: boolean; members: ComboMember[] },
): Promise<ComboInfo> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/combos", {
    method: "POST",
    headers: headers(key),
    body: JSON.stringify(data),
  });
  return asJson(r);
}

export async function updateCombo(
  key: string,
  slug: string,
  data: Partial<{ display_name: string; strategy: string; description: string; enabled: boolean; save_history: boolean; members: ComboMember[] }>,
): Promise<ComboInfo> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/combos/" + encodeURIComponent(slug), {
    method: "PUT",
    headers: headers(key),
    body: JSON.stringify(data),
  });
  return asJson(r);
}

export async function deleteCombo(key: string, slug: string): Promise<void> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/combos/" + encodeURIComponent(slug), {
    method: "DELETE",
    headers: headers(key),
  });
  await asJson(r);
}

export interface OpenAIModel {
  id: string;
  capability: string;
}

export interface OpenAIProviderInfo {
  slug: string;
  base_url: string;
  has_key: boolean;
  api_key_env: string;
  models: OpenAIModel[];
  stream: boolean;
  ready: boolean;
  type: string;
}

export async function fetchOpenAIProviders(key: string): Promise<OpenAIProviderInfo[]> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/openai", { headers: headers(key) });
  return asJson(r);
}

export async function fetchOpenAIProvider(key: string, slug: string): Promise<any> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/openai/" + encodeURIComponent(slug), { headers: headers(key) });
  return asJson(r);
}

export async function createOpenAIProvider(
  key: string,
  data: { slug: string; base_url: string; api_key?: string; api_key_env?: string; models: OpenAIModel[]; stream?: boolean },
): Promise<{ ok: true; slug: string }> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/openai", {
    method: "POST",
    headers: headers(key),
    body: JSON.stringify(data),
  });
  return asJson(r);
}

export async function updateOpenAIProvider(
  key: string,
  slug: string,
  data: Partial<{ base_url: string; api_key: string; api_key_env: string; models: OpenAIModel[]; stream: boolean }>,
): Promise<{ ok: true; slug: string }> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/openai/" + encodeURIComponent(slug), {
    method: "PUT",
    headers: headers(key),
    body: JSON.stringify(data),
  });
  return asJson(r);
}

export async function deleteOpenAIProvider(key: string, slug: string): Promise<void> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/openai/" + encodeURIComponent(slug), {
    method: "DELETE",
    headers: headers(key),
  });
  await asJson(r);
}

/** Lấy danh sách models từ upstream (`GET {base_url}/models`) để khỏi nhập tay.
 * Truyền `slug` khi đang sửa để server dùng lại base_url/key đã lưu. */
export async function discoverOpenAIModels(
  key: string,
  data: { base_url?: string; api_key?: string; api_key_env?: string; slug?: string },
): Promise<{ models: OpenAIModel[]; count: number }> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/openai/discover", {
    method: "POST",
    headers: headers(key),
    body: JSON.stringify(data),
  });
  return asJson(r);
}

export async function fetchSessions(
  key: string,
  query = "",
  model = "",
  archived = false,
  site = "",
): Promise<SessionSummary[]> {
  const base = await apiBase();
  const params = new URLSearchParams();
  if (query) params.set("q", query);
  if (model) params.set("model", model);
  if (archived) params.set("archived", "true");
  if (site) params.set("site", site);
  const r = await fetch(base + "/admin/sessions?" + params, { headers: headers(key) });
  const data = await asJson(r);
  return data.sessions as SessionSummary[];
}

export async function fetchSession(key: string, sessionId: string): Promise<SessionDetail> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/sessions/" + encodeURIComponent(sessionId), {
    headers: headers(key),
  });
  return asJson(r);
}

export async function updateSession(
  key: string,
  sessionId: string,
  values: {
    title?: string;
    pinned?: boolean | number;
    archived?: boolean | number;
    tags?: string[];
  },
): Promise<SessionDetail> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/sessions/" + encodeURIComponent(sessionId), {
    method: "PATCH",
    headers: headers(key),
    body: JSON.stringify(values),
  });
  return asJson(r);
}

export async function deleteSession(key: string, sessionId: string): Promise<void> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/sessions/" + encodeURIComponent(sessionId), {
    method: "DELETE",
    headers: headers(key),
  });
  await asJson(r);
}

export async function deleteSessions(
  key: string,
  values: { ids?: string[]; all?: boolean },
): Promise<number> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/sessions", {
    method: "DELETE",
    headers: headers(key),
    body: JSON.stringify(values),
  });
  const data = await asJson(r);
  return data.deleted as number;
}

export async function forkSession(
  key: string,
  sessionId: string,
  upToSeq: number,
): Promise<SessionDetail> {
  const base = await apiBase();
  const r = await fetch(base + "/admin/sessions/" + encodeURIComponent(sessionId) + "/fork", {
    method: "POST",
    headers: headers(key),
    body: JSON.stringify({ up_to_seq: upToSeq }),
  });
  return asJson(r);
}

export async function exportSession(
  key: string,
  sessionId: string,
  format: "md" | "html" | "json" | "jsonl",
): Promise<Blob> {
  const base = await apiBase();
  const r = await fetch(
    base + "/admin/sessions/" + encodeURIComponent(sessionId) + "/export?format=" + format,
    { headers: headers(key) },
  );
  if (!r.ok) await asJson(r);
  return r.blob();
}

// ------------------------------------------------------------- Google

export type GoogleStatus = "signed_in" | "signed_out" | "verify_required" | "error" | "unknown";

export interface GoogleIdentity {
  profile_id: number;
  email: string;
  has_password: boolean;
  has_totp: boolean;
  recovery_email: string;
  auto_login: boolean;
  status: GoogleStatus;
  /** Các email Google đang đăng nhập trong profile, ngăn cách bằng dấu phẩy. */
  signed_in_as: string;
  detail: string;
  verify_url: string;
  checked_at: number | null;
  updated_at: number;
  waiting?: boolean;
}

export interface GoogleIdentityValues {
  email?: string;
  /** Bỏ trống = giữ mật khẩu cũ. */
  password?: string;
  totp_secret?: string;
  recovery_email?: string;
  auto_login?: boolean;
  clear_password?: boolean;
  clear_totp?: boolean;
}

export interface GoogleSiteResult {
  ok: boolean;
  host: string;
  url: string;
  /** done | already | unsure | no_button | verify_required | error */
  status: string;
  detail: string;
  account?: ProfileAccount;
  /** popup | redirect | silent */
  flow?: string;
  /** Account Google đã dùng khi bật firstAccount. */
  google_account?: string;
}

function googleUrl(base: string, ident: string | number, suffix = ""): string {
  return base + "/admin/profiles/" + encodeURIComponent(String(ident)) + "/google" + suffix;
}

export async function fetchGoogleIdentity(
  key: string,
  ident: string | number,
): Promise<{ identity: GoogleIdentity | null; waiting: boolean }> {
  const base = await apiBase();
  return asJson(await fetch(googleUrl(base, ident), { headers: headers(key) }));
}

export async function saveGoogleIdentity(
  key: string,
  ident: string | number,
  values: GoogleIdentityValues,
): Promise<{ identity: GoogleIdentity }> {
  const base = await apiBase();
  return asJson(await fetch(googleUrl(base, ident), {
    method: "PUT",
    headers: headers(key),
    body: JSON.stringify(values),
  }));
}

export async function deleteGoogleIdentity(key: string, ident: string | number): Promise<void> {
  const base = await apiBase();
  await asJson(await fetch(googleUrl(base, ident), { method: "DELETE", headers: headers(key) }));
}

/** Mở myaccount.google.com trong profile (chạy ẩn) để biết phiên Google còn sống không. */
export async function checkGoogle(key: string, ident: string | number): Promise<{ identity: GoogleIdentity }> {
  const base = await apiBase();
  return asJson(await fetch(googleUrl(base, ident, "/check"), { method: "POST", headers: headers(key) }));
}

/** Kiểm tra rồi tự đăng nhập nếu rớt. `headed` mở cửa sổ và chờ xác minh tay khi cần. */
export async function loginGoogle(
  key: string,
  ident: string | number,
  headed = false,
): Promise<{ identity: GoogleIdentity }> {
  const base = await apiBase();
  return asJson(await fetch(googleUrl(base, ident, "/login"), {
    method: "POST",
    headers: headers(key),
    body: JSON.stringify({ headed }),
  }));
}

/** Đăng nhập các web bằng nút "Continue with Google". `targets` là URL hoặc host. */
export async function loginSitesWithGoogle(
  key: string,
  ident: string | number,
  targets: string[],
  opts: { headed?: boolean; addAccount?: boolean; label?: string; clearData?: boolean; firstAccount?: boolean } = {},
): Promise<{ results: GoogleSiteResult[] }> {
  const base = await apiBase();
  return asJson(await fetch(googleUrl(base, ident, "/sites"), {
    method: "POST",
    headers: headers(key),
    body: JSON.stringify({
      targets,
      headed: opts.headed ?? false,
      add_account: opts.addAccount ?? true,
      label: opts.label ?? "",
      clear_data: opts.clearData ?? false,
      first_account: opts.firstAccount ?? false,
    }),
  }));
}

/** Chạy ngay một vòng watchdog Google cho mọi profile bật tự đăng nhập. */
export async function runGoogleWatchdog(key: string): Promise<{ results: GoogleIdentity[] }> {
  const base = await apiBase();
  return asJson(await fetch(base + "/admin/google/run", { method: "POST", headers: headers(key) }));
}
