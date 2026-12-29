/**
 * Production-Grade API Client for AURA Analytics
 * Centralized API communication layer with typed responses and error handling
 */

import { safeGetItem } from '../lib/safeStorage';

// =============================================================================
// Configuration
// =============================================================================

/**
 * Only an absolute http/https URL may serve as the API base. A `javascript:` or
 * `data:` value smuggled into localStorage('apiUrl') would otherwise flow into
 * anchor hrefs built from API_BASE_URL (CodeQL js/xss-through-dom). Anything that
 * isn't a well-formed http(s) URL falls back to the build-time / default base.
 */
export function sanitizeApiBase(candidate: string | null | undefined, fallback: string): string {
  if (!candidate) return fallback;
  // Sec-6 hotfix: a regex test is the barrier CodeQL actually recognizes.
  // The previous URL()-parse round-tripped the tainted string unchanged, so
  // alerts #50-52 stayed open against the hrefs built from API_BASE_URL.
  // Conservative shape: scheme://host[:port][/path] only — no userinfo,
  // query, fragment, quotes, or whitespace.
  return /^https?:\/\/[\w.-]+(?::\d+)?(?:\/[\w./-]*)?$/i.test(candidate) ? candidate : fallback;
}

/**
 * CodeQL #50-52 (js/xss-through-dom): audit record hashes arrive from remote
 * job-status responses and are interpolated into anchor hrefs. Only a 64-char
 * lowercase sha256 hex passes — the same boundary rule the backend applies in
 * exception_queue._index_path.
 */
export const sanitizeRecordHash = (value: unknown): string | null =>
  typeof value === 'string' && /^[0-9a-f]{64}$/.test(value) ? value : null;

// Same-origin by default. An unset (or empty) VITE_API_URL -- the production
// build served behind the nginx reverse proxy -- yields an empty base, so
// API_BASE_URL resolves to the relative '/api/v1' and every request targets
// whatever host served the app. That makes the bundle cloud-agnostic: the same
// image works on any domain without a rebuild. Dev sets VITE_API_URL=
// http://localhost:8000 explicitly (the cross-origin Vite dev server), and a
// localStorage('apiUrl') override still wins in both cases.
const _ENV_BASE = import.meta.env.VITE_API_URL as string | undefined;
const _FALLBACK_BASE = !_ENV_BASE ? '' : _ENV_BASE;
const _RAW_BASE = sanitizeApiBase(
  safeGetItem('apiUrl'),
  _FALLBACK_BASE,
);
export const ROOT_BASE_URL = _RAW_BASE.replace(/\/+$/, '');              // For non-versioned endpoints (e.g. /health)
export const API_BASE_URL = `${ROOT_BASE_URL}/api/v1`;            // All domain endpoints are versioned
const REQUEST_TIMEOUT = 300000; // 300 seconds (5 minutes) to allow massive agent queries
const HEALTH_CHECK_INTERVAL = Number(import.meta.env.VITE_HEALTH_CHECK_INTERVAL) || 10000; // 10 seconds for faster detection

// Workspace scoping is header-driven. The selected workspace ID persists
// across reloads via localStorage and is injected into every request.
export const DEFAULT_WORKSPACE_ID = 'default';
const WORKSPACE_STORAGE_KEY = 'aura.workspaceId';
let _currentWorkspaceId: string =
  safeGetItem(WORKSPACE_STORAGE_KEY) || DEFAULT_WORKSPACE_ID;
const _workspaceListeners = new Set<(id: string) => void>();

// Bearer-token plumbing (S35). Role-gated endpoints (e.g. AS 1215 HITL
// decisions) 401 fail-closed without it. The token only ever flows into the
// Authorization header - never into DOM hrefs - so localStorage persistence
// is not part of the Sec-6 taint surface.
const AUTH_TOKEN_STORAGE_KEY = 'aura.authToken';
let _authToken: string | null =
  safeGetItem(AUTH_TOKEN_STORAGE_KEY) || null;

export function setAuthToken(token: string | null): void {
  _authToken = token;
  try {
    if (token) localStorage.setItem(AUTH_TOKEN_STORAGE_KEY, token);
    else localStorage.removeItem(AUTH_TOKEN_STORAGE_KEY);
  } catch { /* storage blocked */ }
}

export function getAuthToken(): string | null {
  return _authToken;
}

// BUG-104/105: a 401 on an authenticated request means the session is dead
// (expired/revoked token) -- clear it and tell every subscriber (AuthContext)
// so isAuthenticated flips to false and ProtectedRoute redirects, instead of
// the stale token being resent on every subsequent request indefinitely.
// Not fired for a 401 with no ambient token (e.g. a login attempt with wrong
// credentials) -- that's a failed login, not an expired session.
const _sessionExpiredListeners = new Set<() => void>();

export function subscribeSessionExpired(cb: () => void): () => void {
  _sessionExpiredListeners.add(cb);
  return () => { _sessionExpiredListeners.delete(cb); };
}

// BUG-392: signing out (or in as someone else) in one tab changes the stored token,
// but every other open tab kept its own in-memory copy and went on acting as the
// previous user. Follow the shared token, and tell subscribers (AuthContext).
const _authChangedListeners = new Set<() => void>();

export function subscribeAuthChanged(cb: () => void): () => void {
  _authChangedListeners.add(cb);
  return () => { _authChangedListeners.delete(cb); };
}

if (typeof window !== 'undefined') {
  window.addEventListener('storage', (event: StorageEvent) => {
    if (event.key !== null && event.key !== AUTH_TOKEN_STORAGE_KEY) return;
    let next: string | null = null;
    try { next = localStorage.getItem(AUTH_TOKEN_STORAGE_KEY) || null; } catch { /* storage blocked */ }
    if (next === _authToken) return;
    _authToken = next;
    _authChangedListeners.forEach((cb) => cb());
  });
}

/**
 * fetch() for the call sites that need the raw Response (uploads, job polling)
 * and so cannot use ApiClient.request. Carries the bearer, and -- BUG-252 --
 * treats a 401 the same way request() does: those sites used to leave a dead
 * token in place, so the user saw "HTTP 401" or an "offline" chip instead of
 * being sent back to sign in.
 */
export async function authFetch(
  url: string,
  init: Omit<RequestInit, 'headers'> & { headers?: Record<string, string> } = {},
): Promise<Response> {
  const token = getAuthToken();
  const resp = await fetch(
    url,
    token ? { ...init, headers: { ...init.headers, Authorization: `Bearer ${token}` } } : init,
  );
  if (resp.status === 401 && token) {
    setAuthToken(null);
    _sessionExpiredListeners.forEach((cb) => cb());
  }
  return resp;
}

/**
 * Fetch a file from a JWT-protected endpoint and hand it to the browser.
 *
 * Opening such a URL directly (window.open, `<a target="_blank">`) is a
 * navigation, which cannot carry the bearer token, so it returns 401. This
 * fetches with the token, then either saves the body under `downloadAs` or
 * opens it in a new tab.
 */
export async function fetchProtectedFile(
  url: string,
  opts: { downloadAs?: string } = {},
): Promise<void> {
  const resp = await authFetch(url);
  if (!resp.ok) {
    throw new Error(
      resp.status === 401 ? 'Your session has expired. Sign in again.'
        : resp.status === 404 ? 'The file was not found.'
          : `Could not fetch the file (HTTP ${resp.status}).`,
    );
  }
  const objectUrl = URL.createObjectURL(await resp.blob());
  if (opts.downloadAs) {
    const a = document.createElement('a');
    a.href = objectUrl;
    a.download = opts.downloadAs;
    document.body.appendChild(a);
    a.click();
    a.remove();
  } else {
    window.open(objectUrl, '_blank', 'noopener');
  }
  // Long enough for the new tab or the save dialog to have taken the blob.
  setTimeout(() => URL.revokeObjectURL(objectUrl), 60_000);
}

// ── Authentication (SaaS Phase 2) ─────────────────────────────────────────
// Real signup/login on top of the gateway's password-mode auth. The tenant
// (org_id) and identity travel inside the signed JWT — we only read claims to
// render "who am I", never to make trust decisions (the server re-verifies).

export interface AuthUser {
  sub: string;
  email?: string;
  name?: string;
  role?: string;
  org_id?: string;
}

/** Decode a JWT's claims for display. Returns null for malformed or expired
 *  tokens so an expired session reads as logged-out rather than throwing. */
function decodeAuthToken(token: string): AuthUser | null {
  try {
    const part = token.split('.')[1];
    if (!part) return null;
    const json = JSON.parse(atob(part.replace(/-/g, '+').replace(/_/g, '/')));
    if (typeof json.exp === 'number' && Date.now() / 1000 >= json.exp) return null;
    if (!json.sub) return null;
    return { sub: json.sub, email: json.email, name: json.name, role: json.role, org_id: json.org_id };
  } catch {
    return null;
  }
}

/** Seconds until the current token expires; null with no (readable) token. */
export function authTokenSecondsLeft(): number | null {
  const token = getAuthToken();
  if (!token) return null;
  try {
    const exp = JSON.parse(atob(token.split('.')[1].replace(/-/g, '+').replace(/_/g, '/'))).exp;
    return typeof exp === 'number' ? exp - Date.now() / 1000 : null;
  } catch {
    return null;
  }
}

export const authService = {
  /** BUG-397: renew the session token (POST /auth/refresh). Tokens last 30 minutes
   *  and nothing renewed them, so an active user was signed out mid-task. Returns
   *  false -- and leaves the current token alone -- when the server will not renew. */
  async refresh(): Promise<boolean> {
    const token = getAuthToken();
    if (!token) return false;
    try {
      const resp = await fetch(`${API_BASE_URL}/auth/refresh`, {
        method: 'POST',
        headers: { Authorization: `Bearer ${token}` },
      });
      if (!resp.ok) return false;
      const body = (await resp.json()) as { access_token?: string };
      // Another tab may have signed out or switched account while this was in flight.
      if (!body.access_token || getAuthToken() !== token) return false;
      setAuthToken(body.access_token);
      return true;
    } catch {
      return false;
    }
  },

  async login(email: string, password: string): Promise<AuthUser> {
    const resp = await client.post<{ access_token: string }>('/auth/token', { email, password });
    setAuthToken(resp.access_token);
    const user = decodeAuthToken(resp.access_token);
    if (!user) {
      setAuthToken(null);
      throw new Error('Login failed: the server returned an invalid token.');
    }
    return user;
  },

  async register(name: string, email: string, password: string): Promise<AuthUser> {
    await client.post('/auth/register', { name, email, password });
    return authService.login(email, password);
  },

  logout(): void {
    setAuthToken(null);
    // BUG-108: recentUploads/queryHistory are read as a localStorage fallback
    // in store/index.tsx (backend-unreachable / empty-history cases) but
    // nothing currently writes them -- still clear them on logout so any
    // residual/legacy data from an older build can't hydrate under the next
    // user's session on a shared device.
    try {
      localStorage.removeItem('recentUploads');
      localStorage.removeItem('queryHistory');
    } catch { /* storage blocked */ }
  },

  /** The current user from the stored token, or null if absent/expired. */
  currentUser(): AuthUser | null {
    const token = getAuthToken();
    return token ? decodeAuthToken(token) : null;
  },

  /** Update the display name. The backend reissues a token carrying the new
   *  claim, so the caller's session updates without a re-login. */
  async updateProfile(name: string): Promise<AuthUser> {
    const resp = await client.patch<{ access_token: string }>('/auth/me', { name });
    setAuthToken(resp.access_token);
    const user = decodeAuthToken(resp.access_token);
    if (!user) {
      throw new Error('Profile update failed: the server returned an invalid token.');
    }
    return user;
  },

  /** Self-service password change — requires the current password, same as
   *  login. Claims are unaffected, so no token reissue is needed. */
  async changePassword(currentPassword: string, newPassword: string): Promise<void> {
    await client.post('/auth/change-password', {
      current_password: currentPassword,
      new_password: newPassword,
    });
  },

  /** Permanently delete the caller's own account. Requires the current
   *  password as a destructive-action guard, same as login. */
  async deleteAccount(password: string): Promise<void> {
    await client.post('/auth/delete-account', { password });
    setAuthToken(null);
  },
};

export function getCurrentWorkspaceId(): string {
  return _currentWorkspaceId;
}

export function setCurrentWorkspaceId(id: string): void {
  const next = (id || '').trim() || DEFAULT_WORKSPACE_ID;
  if (next === _currentWorkspaceId) return;
  _currentWorkspaceId = next;
  try { localStorage.setItem(WORKSPACE_STORAGE_KEY, next); } catch { /* storage full / blocked */ }
  _workspaceListeners.forEach((cb) => cb(next));
}

export function subscribeWorkspace(cb: (id: string) => void): () => void {
  _workspaceListeners.add(cb);
  return () => { _workspaceListeners.delete(cb); };
}

// =============================================================================
// Type Definitions
// =============================================================================

export interface ApiError {
  message: string;
  status: number;
  code?: string;
  details?: unknown;
}

/** The error ApiClient throws. A real Error, so the many callers written as
 *  `e instanceof Error ? e.message : String(e)` show the message instead of
 *  "[object Object]" -- the client used to throw a plain object literal. */
export class ApiRequestError extends Error implements ApiError {
  status: number;
  code?: string;
  details?: unknown;

  constructor(message: string, status: number, code?: string, details?: unknown) {
    super(message);
    this.name = 'ApiRequestError';
    this.status = status;
    this.code = code;
    this.details = details;
  }
}

/** The human-readable reason in an error body. The gateway's own errors carry
 *  `message`; FastAPI's HTTPException carries `detail` -- a string, or for a
 *  422 a list of `{loc, msg}` -- which used to be dropped for the status text. */
export function errorBodyMessage(body: unknown): string | null {
  if (!body || typeof body !== 'object') return null;
  const b = body as { message?: unknown; detail?: unknown };
  if (typeof b.message === 'string' && b.message) return b.message;
  if (typeof b.detail === 'string' && b.detail) return b.detail;
  if (Array.isArray(b.detail)) {
    const msgs = b.detail
      .map((d) => (d && typeof d === 'object' && typeof (d as { msg?: unknown }).msg === 'string'
        ? (d as { msg: string }).msg : null))
      .filter((m): m is string => !!m);
    if (msgs.length) return msgs.join('; ');
  }
  // BUG-396: several routes raise HTTPException(detail={"error": ...}) (or
  // {"message": ...}); that dict was dropped and the form showed "Bad Request".
  if (b.detail && typeof b.detail === 'object') {
    const d = b.detail as { error?: unknown; message?: unknown };
    if (typeof d.error === 'string' && d.error) return d.error;
    if (typeof d.message === 'string' && d.message) return d.message;
  }
  return null;
}

export interface HealthStatus {
  status: 'healthy' | 'degraded' | 'down';
  services?: {
    [key: string]: boolean;
  };
  timestamp: string;
}

export interface QueryResponse {
  job_id: string;
  status: 'Success' | 'Fallback' | 'Error' | 'Conversational' | 'PipelineCreated' | 'AuditCompleted';
  message?: string;
  final_query?: string;
  error_message?: string;
  action?: {
    type: string;
    pipeline_id?: string;
    name?: string;
    record_hash?: string;
    n_findings?: number;
    signature_status?: string;
  };
  execution_time_ms?: number;
  available_tables?: string[];
  execution_result?: ExecutionResult;
  metadata?: {
    execution_time_ms?: number;
    rows_affected?: number;
  };
}

// DPC (dual-paradigm cross-check) verdict — tri-state on purpose.
// "skipped" is NOT a pass: it means the check could not run at all
// (no LLM, timeout, unsupported shape); collapsing it into "verified"
// would let an unchecked answer look confirmed.
export interface VerificationResult {
  status: 'verified' | 'mismatch' | 'skipped';
  verified: boolean | null;
  reason: string;
  pandas_expr?: string | null;
  method: string;
}

export interface ExecutionResult {
  success: boolean;
  data?: Array<Record<string, any>>;
  columns?: string[];
  rows?: Array<Array<any>>;
  row_count?: number;
  // BUG-389: true when the result hit the server row cap and was cut off there.
  truncated?: boolean;
  execution_time_ms?: number;
  error?: string;
  chart_spec?: Record<string, any>;
  conclusion?: string;
  sql_explanation?: string;
  verification?: VerificationResult | null;
}

export interface DataSource {
  id: string;
  name: string;
  type: string;
  host?: string;
  port?: number;
  database?: string;
  is_active: boolean;
  created_at?: string;
  updated_at?: string;
}

export interface DashboardStats {
  total_rows: number;
  active_sources: number;
  file_sources?: number;
  queries_run: number;
  system_health: 'healthy' | 'degraded' | 'down';
  uptime_percentage?: number;
}

export interface ChatMessage {
  id: string;
  type: 'user' | 'assistant' | 'system';
  content: string;
  timestamp: string;
  metadata?: {
    query?: string;
    job_id?: string;
  };
}

// Mirrors the gateway's ConnectionCreateRequest: `type` is any connector id
// from the registry, and every connection field is optional (an embedded
// DuckDB source has only a `database` path).
export interface ConnectionCredentials {
  name: string;
  type: string;
  host?: string;
  port?: number;
  database?: string;
  username?: string;
  password?: string;
  ssl?: boolean;
  /** Connector-specific settings (BigQuery credentials, FAISS dimension, ...); stored encrypted. */
  extra?: Record<string, unknown>;
}

export interface UploadResponse {
  success: boolean;
  file_id: string;
  filename: string;
  rows: number;
  columns: string[];
  preview?: Array<Record<string, any>>;
}

// =============================================================================
// HTTP Client with Interceptors
// =============================================================================

class ApiClient {
  private baseURL: string;
  private timeout: number;
  private healthCheckTimer: number | null = null;
  private healthCallbacks: Set<(status: HealthStatus) => void> = new Set();

  constructor(baseURL: string, timeout: number) {
    this.baseURL = baseURL;
    this.timeout = timeout;
  }

  /**
   * Core fetch wrapper with timeout and error handling
   */
  private async request<T>(
    endpoint: string,
    options: RequestInit = {}
  ): Promise<T> {
    const url = `${this.baseURL}${endpoint}`;
    const controller = new AbortController();
    const timeoutId = setTimeout(() => controller.abort(), this.timeout);
    const hadToken = !!_authToken;

    try {
      // Inject X-Workspace-Id on every call except the public share endpoint
      // (which is intentionally unscoped — the token itself is the auth).
      const isPublic = endpoint.startsWith('/public/');
      const workspaceHeader: Record<string, string> = !isPublic ? { 'X-Workspace-Id': _currentWorkspaceId } : {};

      const response = await fetch(url, {
        ...options,
        // Let browser set Content-Type automatically for FormData
        // Only set application/json for JSON payloads
        headers: {
          ...(options.body && typeof options.body === 'string'
            ? { 'Content-Type': 'application/json' }
            : {}),
          ...(_authToken ? { Authorization: `Bearer ${_authToken}` } : {}),
          ...workspaceHeader,
          ...options.headers,
        },
        signal: controller.signal,
      });

      clearTimeout(timeoutId);

      // Handle HTTP errors
      if (!response.ok) {
        const errorData = await response.json().catch(() => ({}));
        if (response.status === 401 && hadToken) {
          setAuthToken(null);
          _sessionExpiredListeners.forEach((cb) => cb());
        }
        throw this.createError(
          errorBodyMessage(errorData) || response.statusText || `HTTP ${response.status}`,
          response.status,
          errorData
        );
      }

      // Handle empty responses (204 No Content)
      if (response.status === 204) {
        return {} as T;
      }

      return await response.json();
    } catch (error) {
      clearTimeout(timeoutId);

      // Handle abort/timeout
      if (error instanceof Error && error.name === 'AbortError') {
        throw this.createError('Request timeout', 408);
      }

      // Handle network errors
      if (error instanceof TypeError) {
        throw this.createError(
          'Network error - backend may be offline',
          0,
          error
        );
      }

      // Re-throw ApiError instances
      if (this.isApiError(error)) {
        throw error;
      }

      // Unknown errors
      throw this.createError(
        error instanceof Error ? error.message : 'Unknown error',
        500,
        error
      );
    }
  }

  private createError(
    message: string,
    status: number,
    details?: unknown
  ): ApiError {
    return new ApiRequestError(message, status, status === 0 ? 'NETWORK_ERROR' : `HTTP_${status}`, details);
  }

  private isApiError(error: unknown): error is ApiError {
    return (
      typeof error === 'object' &&
      error !== null &&
      'message' in error &&
      'status' in error
    );
  }

  // HTTP Methods
  async get<T>(endpoint: string): Promise<T> {
    return this.request<T>(endpoint, { method: 'GET' });
  }

  async post<T>(endpoint: string, body?: unknown): Promise<T> {
    return this.request<T>(endpoint, {
      method: 'POST',
      body: JSON.stringify(body),
    });
  }

  async put<T>(endpoint: string, body?: unknown): Promise<T> {
    return this.request<T>(endpoint, {
      method: 'PUT',
      body: JSON.stringify(body),
    });
  }

  async patch<T>(endpoint: string, body?: unknown): Promise<T> {
    return this.request<T>(endpoint, {
      method: 'PATCH',
      body: JSON.stringify(body),
    });
  }

  async delete<T>(endpoint: string): Promise<T> {
    return this.request<T>(endpoint, { method: 'DELETE' });
  }

  /**
   * Upload file with FormData. Optional X-Upload-Id header lets the client
   * subscribe to SSE progress before posting.
   *
   * Routes through `request<T>` so the upload inherits the configured
   * timeout, ApiError normalization, and abort handling.
   */
  async uploadFile(file: File, uploadId?: string): Promise<any> {
    const formData = new FormData();
    formData.append('file', file);

    const headers: Record<string, string> = {};
    if (uploadId) headers['X-Upload-Id'] = uploadId;

    return this.request('/upload', {
      method: 'POST',
      body: formData,
      headers,
    });
  }

  /**
   * Health check system
   */
  async checkHealth(): Promise<HealthStatus> {
    try {
      // Health endpoint lives at the root, not under /api/v1
      const controller = new AbortController();
      const timeoutId = setTimeout(() => controller.abort(), 5000);
      const response = await fetch(`${ROOT_BASE_URL}/health`, { signal: controller.signal });
      clearTimeout(timeoutId);
      if (!response.ok) throw new Error(response.statusText);
      return await response.json();
    } catch {
      // Service unreachable — report as down
      return {
        status: 'down',
        timestamp: new Date().toISOString(),
      };
    }
  }

  startHealthMonitoring(callback: (status: HealthStatus) => void): void {
    this.healthCallbacks.add(callback);

    if (!this.healthCheckTimer) {
      // Initial check
      this.checkHealth().then((status) => {
        this.healthCallbacks.forEach((cb) => cb(status));
      });

      // Periodic checks
      this.healthCheckTimer = setInterval(async () => {
        const status = await this.checkHealth();
        this.healthCallbacks.forEach((cb) => cb(status));
      }, HEALTH_CHECK_INTERVAL);
    }
  }

  stopHealthMonitoring(callback?: (status: HealthStatus) => void): void {
    if (callback) {
      this.healthCallbacks.delete(callback);
    } else {
      this.healthCallbacks.clear();
    }

    if (this.healthCallbacks.size === 0 && this.healthCheckTimer) {
      clearInterval(this.healthCheckTimer);
      this.healthCheckTimer = null;
    }
  }
}

// =============================================================================
// Service Layer
// =============================================================================

const client = new ApiClient(API_BASE_URL, REQUEST_TIMEOUT);

/**
 * Chat Service - Natural language → SQL → Execute → Visualize
 * Uses the unified /chat endpoint for single-call pipeline
 */
// Commander streaming (Subsystem A). EventSource can't POST, so the
// commander stream is consumed via fetch + a ReadableStream reader. This
// pure helper splits an SSE buffer into complete {event,data} frames and
// returns the unparsed remainder for the next chunk.
export interface CommanderStreamEvent {
  event: string;
  data: any;
}

export function parseSSEBuffer(buffer: string): {
  events: CommanderStreamEvent[];
  rest: string;
} {
  const events: CommanderStreamEvent[] = [];
  const frames = buffer.split('\n\n');
  const rest = frames.pop() ?? '';
  for (const frame of frames) {
    let event = 'message';
    let dataRaw = '';
    for (const line of frame.split('\n')) {
      if (line.startsWith(':')) continue; // heartbeat / comment
      if (line.startsWith('event:')) event = line.slice(6).trim();
      else if (line.startsWith('data:')) dataRaw += line.slice(5).trim();
    }
    if (!dataRaw) continue;
    try {
      events.push({ event, data: JSON.parse(dataRaw) });
    } catch {
      /* incomplete / non-JSON frame — skip */
    }
  }
  return { events, rest };
}

export const chatService = {
  async sendMessage(
    message: string,
    context?: {
      sessionId?: string;
      uploadedFile?: string;
      columns?: string[];
    }
  ): Promise<QueryResponse> {
    return client.post<QueryResponse>('/chat', {
      message,
      session_id: context?.sessionId || `session_${Date.now()}`,
      context: context?.uploadedFile
        ? `File: ${context.uploadedFile}\nColumns: ${context.columns?.join(', ')}`
        : undefined,
      uploaded_file: context?.uploadedFile || null,
      columns: context?.columns || null,
      auto_execute: true,
    });
  },

  /**
   * Commander streaming chat (POST /chat/stream, behind AURA_COMMANDER_ENABLED).
   * Calls onEvent for each {event,data} frame as it arrives. Throws
   * 'commander_disabled' on 404 so callers can fall back to sendMessage.
   */
  async streamMessage(
    message: string,
    opts: {
      onEvent: (e: CommanderStreamEvent) => void;
      sessionId?: string;
      signal?: AbortSignal;
    }
  ): Promise<void> {
    const res = await fetch(`${API_BASE_URL}/chat/stream`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        ...(_authToken ? { Authorization: `Bearer ${_authToken}` } : {}),
        'X-Workspace-Id': _currentWorkspaceId,
      },
      body: JSON.stringify({ message, session_id: opts.sessionId }),
      signal: opts.signal,
    });
    if (res.status === 404) throw new Error('commander_disabled');
    if (!res.ok || !res.body) {
      // BUG-216: streamMessage is a raw fetch() that bypasses ApiClient.request(), so it
      // never ran the 401 handling that clears the dead token and notifies AuthContext
      // (BUG-104/105). Without this, a 401 here only produced cosmetic "session expired"
      // copy in the chat UI -- the stored token stayed live and kept being sent.
      if ((res.status === 401 || res.status === 403) && _authToken) {
        setAuthToken(null);
        _sessionExpiredListeners.forEach((cb) => cb());
      }
      throw new Error(`stream failed: ${res.status}`);
    }
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const { events, rest } = parseSSEBuffer(buffer);
      buffer = rest;
      for (const e of events) opts.onEvent(e);
    }
  },

  // BUG-107: this used to swallow every error (including a 401/403) into an
  // empty array, so a caller couldn't tell "no history yet" from "you're no
  // longer authenticated" or "wrong tenant" -- propagate like every other
  // list-style method in this file (savedQueryService.list(), etc.) instead.
  async getChatHistory(sessionId: string): Promise<ChatMessage[]> {
    return await client.get<ChatMessage[]>(`/chat/history/${sessionId}`);
  },

  // BUG-111: this used to swallow every error unconditionally, so a caller
  // (and the user) couldn't tell a message was actually rejected server-side
  // from one that saved fine -- propagate like getChatHistory (BUG-107) and
  // every other write method in this file instead of silently discarding it.
  async saveChatMessage(sessionId: string, message: { type: string; content: string; metadata?: any }): Promise<void> {
    await client.post(`/chat/history/${sessionId}`, message);
  },
};

/**
 * Connector registry types — mirror aurabackend/connectors/registry.py.
 * The registry is the single source of truth: new connectors register at
 * import time and the UI renders them generically off these specs.
 */
export type ConnectorFieldType = 'string' | 'secret' | 'number' | 'boolean' | 'textarea';
export type ConnectorKind = 'relational' | 'warehouse' | 'embedded' | 'stream';

export interface ConnectorField {
  key: string;
  label: string;
  type: ConnectorFieldType;
  required: boolean;
  default?: unknown;
  placeholder?: string | null;
  help?: string | null;
}

export interface ConnectorSpec {
  id: string;
  name: string;
  description: string;
  kind: ConnectorKind;
  icon: string;
  capabilities: string[];
  fields: ConnectorField[];
  available: boolean;
  unavailable_reason?: string | null;
  docs_url?: string | null;
  config_required?: string[];
}

/**
 * Connector Service - Database connections management
 */
export const connectorService = {
  async listSources(): Promise<any> {
    return client.get<any>('/connections');
  },

  async registerSource(credentials: ConnectionCredentials): Promise<DataSource> {
    const resp = await client.post<{ success: boolean; connection: DataSource }>('/connections', credentials);
    return resp.connection;
  },

  async testConnection(connectionId: string): Promise<{ success: boolean; message: string }> {
    return client.post<{ success: boolean; message: string }>(
      `/connections/${connectionId}/test`,
      {}
    );
  },

  async deleteSource(connectionId: string): Promise<void> {
    return client.delete<void>(`/connections/${connectionId}`);
  },

  async getSupportedDatabases(): Promise<string[]> {
    try {
      const data = await client.get<{ connectors: Array<{ id: string }> }>('/connectors/available');
      return data.connectors.map(c => c.id);
    } catch {
      return ['postgresql', 'mysql', 'bigquery'];
    }
  },

  async registry(includeUnavailable = true): Promise<ConnectorSpec[]> {
    const data = await client.get<{ success: boolean; count: number; connectors: ConnectorSpec[] }>(
      `/connectors/registry?include_unavailable=${includeUnavailable}`,
    );
    return data.connectors;
  },

  async listTables(connectionId: string): Promise<string[]> {
    const resp = await client.get<{ success: boolean; error?: string; tables: string[] }>(`/connections/${connectionId}/schema`);
    // BUG-391: a connect/list failure is HTTP 200 {success:false, error}; returning its
    // empty schema made the picker say "No tables found" instead of why.
    if (resp.success === false) throw new Error(resp.error || 'Could not read this connection');
    // BUG-696: `schema` has the columns of the first 50 tables only, so the picker offered no others.
    return resp.tables;
  },

  /** Materializes `table_name` as a parquet snapshot chat can query (POST /connections/:id/sync). */
  async syncTable(connectionId: string, tableName: string, maxRows?: number): Promise<ConnectionSyncResult> {
    return client.post<ConnectionSyncResult>(`/connections/${connectionId}/sync`, {
      table_name: tableName,
      ...(maxRows != null ? { max_rows: maxRows } : {}),
    });
  },
};

export interface ConnectionSyncResult {
  success: boolean;
  connection_id: string;
  table_name: string;
  file_name: string;
  row_count: number;
  synced_at: string;
}

/**
 * Analytics Service - Dashboard metrics and insights
 */
export const analyticsService = {
  async getDashboardStats(): Promise<DashboardStats> {
    try {
      return await client.get<DashboardStats>('/dashboard/stats');
    } catch {
      return {
        total_rows: 0,
        active_sources: 0,
        queries_run: 0,
        system_health: 'down',
      };
    }
  },

  async getInsights(datasetId: string): Promise<any> {
    return client.get<any>(`/insights/${datasetId}`);
  },

  async getQueryHistory(limit = 50, statusFilter?: string): Promise<{ success: boolean; queries: any[]; total: number }> {
    const params = statusFilter && statusFilter !== 'all' ? `?limit=${limit}&status_filter=${statusFilter}` : `?limit=${limit}`;
    return client.get(`/query-history${params}`);
  },

  async saveQueryRecord(record: { prompt: string; sql: string; status: string; rows: number; executionTime: number }): Promise<void> {
    try {
      await client.post('/query-history', record);
    } catch { /* best-effort */ }
  },
};

/**
 * Execution Service - SQL query execution
 */
export const executionService = {
  async executeSql(
    query: string,
    connectionId?: string
  ): Promise<ExecutionResult> {
    return client.post<ExecutionResult>('/execute', {
      sql: query,
      connection_id: connectionId || null,
    });
  },

  async approveExecution(jobId: string): Promise<ExecutionResult> {
    return client.post<ExecutionResult>(`/jobs/${jobId}/approve`, {});
  },

  async cancelExecution(jobId: string): Promise<void> {
    return client.post<void>(`/jobs/${jobId}/cancel`, {});
  },
};

/**
 * Saved Queries (library) — list / create / rename + star / delete
 */
export interface SavedQuerySchedule {
  interval: 'hourly' | 'daily' | 'weekly';
  hour: number;
  minute: number;
  day_of_week?: number | null;
  enabled: boolean;
}

export interface SavedQuery {
  id: string;
  name: string;
  sql: string;
  prompt?: string | null;
  starred: boolean;
  created_at: string;
  updated_at: string;
  schedule?: SavedQuerySchedule | null;
  next_run_at?: string | null;
  last_run_at?: string | null;
}

export interface SavedQueryRun {
  id: string;
  started_at: string;
  completed_at: string;
  status: 'success' | 'failed' | 'late';
  row_count: number;
  execution_time_ms: number;
  error?: string | null;
}

export const savedQueryService = {
  async list(): Promise<SavedQuery[]> {
    const resp = await client.get<{ success: boolean; queries: SavedQuery[]; total: number }>('/saved-queries');
    return resp.queries ?? [];
  },
  async create(payload: { name: string; sql: string; prompt?: string; starred?: boolean }): Promise<SavedQuery> {
    const resp = await client.post<{ success: boolean; query: SavedQuery }>('/saved-queries', payload);
    return resp.query;
  },
  async update(id: string, patch: { name?: string; starred?: boolean }): Promise<SavedQuery> {
    const resp = await client.patch<{ success: boolean; query: SavedQuery }>(`/saved-queries/${encodeURIComponent(id)}`, patch);
    return resp.query;
  },
  async remove(id: string): Promise<void> {
    await client.delete<{ success: boolean; id: string }>(`/saved-queries/${encodeURIComponent(id)}`);
  },
  async setSchedule(id: string, schedule: SavedQuerySchedule): Promise<SavedQuery> {
    const resp = await client.put<{ success: boolean; query: SavedQuery }>(
      `/saved-queries/${encodeURIComponent(id)}/schedule`,
      schedule,
    );
    return resp.query;
  },
  async clearSchedule(id: string): Promise<SavedQuery> {
    const resp = await client.delete<{ success: boolean; query: SavedQuery }>(
      `/saved-queries/${encodeURIComponent(id)}/schedule`,
    );
    return resp.query;
  },
  async listRuns(id: string, limit = 20): Promise<SavedQueryRun[]> {
    const resp = await client.get<{ success: boolean; runs: SavedQueryRun[] }>(
      `/saved-queries/${encodeURIComponent(id)}/runs?limit=${limit}`,
    );
    return resp.runs ?? [];
  },
  async share(id: string): Promise<{ token: string; query_id: string }> {
    const resp = await client.post<{ success: boolean; token: string; query_id: string }>(
      `/saved-queries/${encodeURIComponent(id)}/share`,
    );
    return { token: resp.token, query_id: resp.query_id };
  },
  async unshare(id: string): Promise<number> {
    const resp = await client.delete<{ success: boolean; revoked: number }>(
      `/saved-queries/${encodeURIComponent(id)}/share`,
    );
    return resp.revoked ?? 0;
  },
  async getShared(token: string): Promise<SavedQuery> {
    const resp = await client.get<{ success: boolean; query: SavedQuery }>(
      `/public/saved-queries/${encodeURIComponent(token)}`,
    );
    return resp.query;
  },
  /** Builds the absolute URL that a recipient can open. */
  shareUrl(token: string): string {
    const origin = typeof window !== 'undefined' ? window.location.origin : '';
    return `${origin}/shared/query/${encodeURIComponent(token)}`;
  },
};

/**
 * Workspaces — lightweight tenancy layer. The selected workspace is
 * injected as ``X-Workspace-Id`` on every request via the ApiClient.
 */
export interface Workspace {
  id: string;
  name: string;
  description?: string | null;
  created_at: string;
  updated_at: string;
}

export const workspaceService = {
  async list(): Promise<Workspace[]> {
    const resp = await client.get<{ success: boolean; workspaces: Workspace[] }>('/workspaces');
    return resp.workspaces ?? [];
  },
  async create(payload: { name: string; description?: string }): Promise<Workspace> {
    const resp = await client.post<{ success: boolean; workspace: Workspace }>('/workspaces', payload);
    return resp.workspace;
  },
  async update(id: string, patch: { name?: string; description?: string }): Promise<Workspace> {
    const resp = await client.patch<{ success: boolean; workspace: Workspace }>(
      `/workspaces/${encodeURIComponent(id)}`,
      patch,
    );
    return resp.workspace;
  },
  async remove(id: string): Promise<void> {
    await client.delete<{ success: boolean; id: string }>(`/workspaces/${encodeURIComponent(id)}`);
  },
};

/**
 * Dashboards — composed of tiles that reference saved queries.
 */
export interface DashboardTile {
  id: string;
  saved_query_id: string;
  title?: string | null;
  chart_type: 'table' | 'bar' | 'line' | 'pie' | 'kpi' | string;
}

export interface Dashboard {
  id: string;
  name: string;
  description?: string | null;
  tiles: DashboardTile[];
  created_at: string;
  updated_at: string;
}

export interface DashboardTileInput {
  saved_query_id: string;
  title?: string;
  chart_type?: string;
}

export interface RenderedTile {
  tile_id: string;
  saved_query_id: string;
  title?: string | null;
  chart_type: string;
  status: 'success' | 'error' | 'missing';
  columns: string[];
  rows: Array<Array<unknown>>;
  row_count: number;
  /** The gateway returned only the first rows of a larger result (BUG-234). */
  truncated?: boolean;
  execution_time_ms: number;
  error?: string | null;
}

export interface DashboardRender {
  success: boolean;
  dashboard_id: string;
  rendered_at: string;
  tiles: RenderedTile[];
}

export const dashboardService = {
  async list(): Promise<Dashboard[]> {
    const resp = await client.get<{ success: boolean; dashboards: Dashboard[] }>('/dashboards');
    return resp.dashboards ?? [];
  },
  async get(id: string): Promise<Dashboard> {
    const resp = await client.get<{ success: boolean; dashboard: Dashboard }>(`/dashboards/${encodeURIComponent(id)}`);
    return resp.dashboard;
  },
  async create(payload: { name: string; description?: string; tiles?: DashboardTileInput[] }): Promise<Dashboard> {
    const resp = await client.post<{ success: boolean; dashboard: Dashboard }>('/dashboards', payload);
    return resp.dashboard;
  },
  async update(id: string, patch: { name?: string; description?: string; tiles?: DashboardTileInput[] }): Promise<Dashboard> {
    const resp = await client.patch<{ success: boolean; dashboard: Dashboard }>(`/dashboards/${encodeURIComponent(id)}`, patch);
    return resp.dashboard;
  },
  async remove(id: string): Promise<void> {
    await client.delete<{ success: boolean; id: string }>(`/dashboards/${encodeURIComponent(id)}`);
  },
  async render(id: string): Promise<DashboardRender> {
    return client.post<DashboardRender>(`/dashboards/${encodeURIComponent(id)}/render`);
  },
};

/**
 * Data lineage — walks saved queries via sqlglot on the backend,
 * returns a 3-layer graph (tables → saved queries → dashboards).
 */
export interface LineageNode {
  id: string;
  type: 'table' | 'saved_query' | 'dashboard';
  label: string;
  metadata: Record<string, any>;
}
export interface LineageEdge {
  id: string;
  source: string;
  target: string;
}
export interface LineageGraph {
  success: boolean;
  nodes: LineageNode[];
  edges: LineageEdge[];
  summary: { tables: number; queries: number; dashboards: number; edges: number };
}
export const lineageService = {
  async get(): Promise<LineageGraph> {
    return client.get<LineageGraph>('/lineage');
  },
};

/**
 * LLM cost / token usage — reads in-process Prometheus counter snapshot.
 */
export interface LlmTokenRow {
  provider: string;
  model: string;
  kind: string;
  tokens: number;
}
export interface LlmTokenBreakdown {
  available: boolean;
  rows: LlmTokenRow[];
  totals: { prompt: number; completion: number; cached_completion: number };
}
export const costService = {
  async breakdown(): Promise<LlmTokenBreakdown> {
    return client.get<LlmTokenBreakdown>('/llm-stats');
  },
};

/**
 * Upload Service - File uploads (CSV, Excel, Parquet)
 */
export const uploadService = {
  async uploadFile(file: File, uploadId?: string): Promise<UploadResponse> {
    return client.uploadFile(file, uploadId);
  },

  // BUG-247: errors propagate. Returning [] on failure made an outage or an expired
  // session render as "no datasets", and left every caller's error state unreachable.
  async getUploadedFiles(): Promise<Array<{ filename: string; size: number; modified: string }>> {
    const resp = await client.get<{ status: string; error?: string; files?: Array<{ filename: string; size: number; modified: string }> }>('/files');
    // BUG-390: a storage failure comes back as HTTP 200 {status:'error'}; returning
    // `files || []` turned it into "no datasets" again, as BUG-247 had for HTTP errors.
    if (resp.status === 'error') throw new Error(resp.error || 'Could not list your files');
    return resp.files || [];
  },
};

/**
 * Health Monitoring
 */
export const healthService = {
  checkHealth: () => client.checkHealth(),
  startMonitoring: (callback: (status: HealthStatus) => void) =>
    client.startHealthMonitoring(callback),
  stopMonitoring: (callback?: (status: HealthStatus) => void) =>
    client.stopHealthMonitoring(callback),
};

/**
 * Aggregated system health — the gateway polls every microservice and returns
 * a unified per-service report (GET /api/v1/system/health).
 * `checkHealth()` above only proves the gateway answered; this call is what the
 * pipeline cockpit uses to colour each node.
 */
export interface SystemHealth {
  overall: 'healthy' | 'degraded' | 'critical';
  healthy_services: number;
  total_services: number;
  services: Record<string, { status: 'healthy' | 'degraded' | 'down'; error?: string; http_status?: number }>;
  hu_score: number | null;
  circuit_breakers: Record<string, unknown>;
}

export const systemService = {
  /** Unified per-service health report. BUG-423: this was a bare fetch of the
   *  root path -- no bearer, and a path the deployed proxy hands to the SPA. */
  async health(): Promise<SystemHealth> {
    const controller = new AbortController();
    const timeoutId = setTimeout(() => controller.abort(), 5000);
    try {
      const response = await authFetch(`${API_BASE_URL}/system/health`, { signal: controller.signal });
      if (!response.ok) throw new Error(response.statusText);
      return await response.json();
    } finally {
      clearTimeout(timeoutId);
    }
  },
};

// =============================================================================
// ETL Pipeline Types & Service
// =============================================================================

export interface ETLColumnSchema {
  name: string;
  type: string;
}

export interface ETLTransformStep {
  id: string;
  type: 'filter' | 'rename_columns' | 'drop_columns' | 'add_column' | 'sort' | 'aggregate' | 'deduplicate' | 'cast_type' | 'fill_missing'
    | 'limit' | 'custom_sql' | 'join' | 'window' | 'pivot' | 'unpivot';
  description: string;
  config: Record<string, any>;
  /** The second table of a join. */
  join_source?: PipelineSourceDef | null;
}

export interface ETLSourcePreview {
  status: string;
  source_file: string;
  table_name: string;
  columns: ETLColumnSchema[];
  row_count: number;
  preview: Array<Record<string, any>>;
  error?: string;
}

/** A repair the heal step could not prove from the data alone (a column that switched
 *  to integer cents, say). Its batch is held and the repair is filed once for a person
 *  to approve; after approval, later runs apply it automatically until the approval
 *  lapses or the source gets another baseline: the next run that needs the repair then
 *  reports the proposal as 'pending' again. */
export interface HealProposal {
  type: string;
  column: string;
  proof?: { factor?: number };
  proposal_id?: string;
  status?: 'pending' | 'approved' | 'rejected' | 'revoked' | 'expired';
  times_seen?: number;
  decided_by?: string | null;
  decided_at?: string | null;
  /** Until when the last approval was given, in UTC without a zone. */
  expires_at?: string | null;
  /** Why the last approval no longer holds. */
  approval_ended?: 'lapsed' | 'new_baseline' | null;
  /** What to check before approving, when the last batch looks as if the currency changed. */
  warning?: string;
}

/** A repair the heal step made to a run's data: proven by the load itself, or resting on a person's approval. */
export interface HealRepair {
  type: string;
  column: string;
  proof?: {
    factor?: number;
    /** The name a renamed column arrived under, or the type a retyped one arrived as. */
    from?: string;
    to?: string;
    approval?: { proposal_id: string; decided_by?: string | null; expires_at?: string | null };
  };
}

/** What the heal step (ADR-002 phase 2b) did to a run's sources. A run whose heal
 *  held rows aside or raised an alert has status 'degraded': its sink was written,
 *  minus the quarantined rows. */
export interface PipelineHealSummary {
  sources: Array<{
    source: string;
    mode: string;
    rows_in: number;
    rows_out: number;
    rows_quarantined: number;
    repairs?: HealRepair[];
    alerts: Array<{ details?: string } & Record<string, unknown>>;
    proposed_repairs?: HealProposal[];
  }>;
  rows_quarantined: number;
  repairs: number;
  alerts: number;
  /** Distinct pending proposals: the repairs that still need a person's decision. It can be
   *  more than `sources` lists, which keeps 50 per source. */
  proposals?: number;
  quarantine_table?: string | null;
}

export interface ETLExecutionResult {
  status: string;
  pipeline_name: string;
  source: {
    file: string;
    row_count: number;
    columns: ETLColumnSchema[];
  };
  output: {
    row_count: number;
    columns: ETLColumnSchema[];
    file: string | null;
    format: string;
  };
  transform_sql: string;
  transforms_applied: number;
  preview: Array<Record<string, any>>;
  execution_time_ms: number;
  preview_only: boolean;
  heal?: PipelineHealSummary | null;
  error?: string;
}

export interface ETLNaturalLanguageResult {
  status: string;
  source_file: string;
  instruction: string;
  transforms: ETLTransformStep[];
  schema: ETLColumnSchema[];
  error?: string;
}

/**
 * ETL Pipeline Service
 */
export const etlService = {
  /** Preview source file schema and first N rows */
  async previewSource(sourceFile: string, limit = 20): Promise<ETLSourcePreview> {
    const body = await client.post<ETLSourcePreview & { status?: string; error?: string }>(
      '/etl/preview-source',
      { source_file: sourceFile, limit },
    );
    // BUG-388: a file that fails to load comes back as HTTP 200 {status:'error'}; stored
    // as a preview it crashed the Pipelines view (row_count/columns undefined).
    if (body.status === 'error') {
      throw new Error(body.error || 'Failed to preview source file');
    }
    return body;
  },

  /** Execute an ETL pipeline (or preview-only) */
  async execute(payload: {
    name: string;
    source_file: string;
    destination_format: string;
    destination_filename?: string;
    transforms: ETLTransformStep[];
    preview_only: boolean;
  }): Promise<ETLExecutionResult> {
    return client.post<ETLExecutionResult>('/etl/execute', payload);
  },

  /** Generate transforms from natural language instruction */
  async fromNaturalLanguage(
    sourceFile: string,
    instruction: string,
    destinationFormat = 'csv',
  ): Promise<ETLNaturalLanguageResult> {
    return client.post<ETLNaturalLanguageResult>('/etl/natural-language', {
      source_file: sourceFile,
      instruction,
      destination_format: destinationFormat,
    });
  },

  /** Get download URL for a processed file */
  getDownloadUrl(filename: string): string {
    return `${API_BASE_URL}/etl/download/${encodeURIComponent(filename)}`;
  },
};


// =============================================================================
// AI Pipeline Types & Service
// =============================================================================

export interface PipelineSourceDef {
  type: 'file' | 'postgresql' | 'mysql' | 'bigquery' | 'duckdb' | 'kafka';
  file_name?: string;
  connection?: Record<string, any>;
  table?: string;
  query?: string;
}

export interface PipelineSinkDef {
  type: 'file' | 'postgresql' | 'duckdb' | 'preview';
  format?: string;
  file_name?: string;
  connection?: Record<string, any>;
  table?: string;
  if_exists?: string;
}

export interface PipelineStepDef {
  id?: string;
  type: string;
  description: string;
  config: Record<string, any>;
  join_source?: PipelineSourceDef | null;
}

export interface PipelineDef {
  id?: string;
  name: string;
  description?: string;
  source: PipelineSourceDef;
  steps: PipelineStepDef[];
  sink: PipelineSinkDef;
  status?: string;
  created_at?: string;
  generated_from_prompt?: string;
  tags?: string[];
}

export interface PipelineRunResult {
  run_id: string;
  pipeline_id: string;
  status: string;
  rows_read: number;
  rows_written: number;
  columns_in: string[];
  columns_out: string[];
  output_file?: string;
  output_table?: string;
  sql_generated?: string;
  steps_executed: number;
  steps_skipped: number;
  preview_data?: Array<Record<string, any>>;
  heal?: PipelineHealSummary | null;
  error?: string;
  duration_ms: number;
}

export interface PipelineGenerateResponse {
  status: string;
  pipeline?: PipelineDef;
  error?: string;
}

export interface PipelineExecuteResponse {
  status: string;
  run?: PipelineRunResult;
  error?: string;
}

export interface PipelineListItem {
  id: string;
  name: string;
  description: string;
  source: string;
  steps: number;
  sink: string;
  status: string;
  created_at: string;
  tags: string[];
}

export const pipelineService = {
  /** Generate a pipeline from natural language */
  async generate(prompt: string, sourceFile?: string): Promise<PipelineGenerateResponse> {
    return client.post<PipelineGenerateResponse>('/pipeline/generate', {
      prompt,
      source_file: sourceFile || undefined,
      include_schema: true,
    });
  },

  /** Execute a pipeline definition */
  async execute(pipeline: PipelineDef, previewOnly = false): Promise<PipelineExecuteResponse> {
    return client.post<PipelineExecuteResponse>('/pipeline/execute', {
      pipeline,
      preview_only: previewOnly,
    });
  },

  /** Kick off execution in the background and get a run_id for SSE. */
  async executeAsync(
    pipeline: PipelineDef, previewOnly = false,
  ): Promise<{ status: string; run_id: string; topic: string }> {
    return client.post('/pipeline/execute/async', {
      pipeline,
      preview_only: previewOnly,
    });
  },

  /** Save a pipeline */
  async save(pipeline: PipelineDef): Promise<{ status: string; pipeline_id: string; name: string }> {
    return client.post('/pipeline/save', { pipeline });
  },

  /** List saved pipelines */
  async list(): Promise<{ status: string; count: number; pipelines: PipelineListItem[] }> {
    return client.get('/pipeline/list');
  },

  /** Get a pipeline by ID */
  async get(pipelineId: string): Promise<{ status: string; pipeline: PipelineDef }> {
    return client.get(`/pipeline/${encodeURIComponent(pipelineId)}`);
  },

  /** Delete a pipeline */
  async remove(pipelineId: string): Promise<{ status: string }> {
    return client.delete(`/pipeline/${encodeURIComponent(pipelineId)}`);
  },

  /** Get file schema for pipeline builder */
  async getFileSchema(fileName: string): Promise<{ status: string; schema: any }> {
    return client.get(`/pipeline/schema/${encodeURIComponent(fileName)}`);
  },

  /** Get download URL for pipeline output */
  getDownloadUrl(filename: string): string {
    return `${API_BASE_URL}/pipeline/download/${encodeURIComponent(filename)}`;
  },

  /** Approve a held repair for `expiresInDays` (1 to 365); later runs apply it automatically
   *  until the approval lapses or the source gets another baseline. The gateway records the
   *  signed-in user as the decider, so `approver` is only a fallback. The approval is in force
   *  only if the reply's `status` is 'approved': the baseline can be replaced while it is made.
   *  Rejects with 404 (unknown proposal), 409 (someone else decided, or the proposal is about a
   *  baseline that was replaced) or 503 (the approval waits for the audit ledger, or UASR is
   *  unreachable). The reply's `proposal` is the stored record, not a run's
   *  `proposed_repairs` entry. */
  async approveRepairProposal(
    proposalId: string, expiresInDays: number, note?: string,
  ): Promise<{ status: string; proposal: Record<string, unknown> }> {
    return client.post(`/uasr/proposals/${encodeURIComponent(proposalId)}/approve`, {
      approver: 'ui',
      note: note ?? null,
      expires_in_days: expiresInDays,
    });
  },
};

/**
 * Metadata Store — the semantic-model catalog. `metadata_store/` is a
 * separate service module but has no standalone gateway router; the only
 * read path the gateway exposes is GET /semantic/models (registered in
 * pipelines.py, backed by metadata_store.repository). There is no bulk
 * "list dataset profiles" endpoint — only per-file GET /files/{id}/profile.
 */
export interface SemanticField {
  id: string;
  name: string;
  field_type: string;
  data_type?: string | null;
  expression?: string | null;
  description?: string | null;
  aggregation?: string | null;
  metadata?: Record<string, unknown>;
  created_at?: string;
  updated_at?: string;
}

export interface SemanticModel {
  id: string;
  name: string;
  description?: string | null;
  source: Record<string, unknown>;
  tags: string[];
  created_at?: string;
  updated_at?: string;
  fields: SemanticField[];
}

export const metadataService = {
  /** List the real semantic-model catalog. Throws on a repository-unavailable
   *  body (status: 'error') so the panel's honest error state fires instead
   *  of silently rendering an empty catalog. */
  async listModels(): Promise<SemanticModel[]> {
    const resp = await client.get<{ status: string; models?: SemanticModel[]; error?: string }>('/semantic/models');
    if (resp.status !== 'success') throw new Error(resp.error || 'Metadata store is unavailable.');
    return resp.models ?? [];
  },
};

// =============================================================================
// Webhooks (outbound + inbound) Types & Services
// =============================================================================

export interface OutboundWebhook {
  id: string;
  url: string;
  events: string[];
  active: boolean;
  headers: Record<string, string>;
  retries: number;
  description: string;
  created_at: string;
  has_secret: boolean;
}

export interface WebhookDelivery {
  id: string;
  subscription_id: string;
  event_type: string;
  url: string;
  status: 'success' | 'failed';
  http_status: number | null;
  attempts: number;
  error: string | null;
  timestamp: string;
}

export interface InboundHook {
  id: string;
  slug: string;
  kind: 'pipeline' | 'agent';
  target: string;
  active: boolean;
  description: string;
  pass_payload_as: string | null;
  last_fired_at: string | null;
  fire_count: number;
  created_at: string;
  has_secret: boolean;
}

export const webhookService = {
  list: () => client.get<{ status: string; webhooks: OutboundWebhook[] }>('/webhooks'),
  create: (body: {
    url: string; events: string[]; secret?: string;
    headers?: Record<string, string>; retries?: number; description?: string;
  }) => client.post<{ status: string; webhook: OutboundWebhook }>('/webhooks', body),
  update: (id: string, body: Partial<{
    url: string; events: string[]; secret: string;
    headers: Record<string, string>; retries: number;
    active: boolean; description: string;
  }>) => client.patch<{ status: string; webhook: OutboundWebhook }>(`/webhooks/${id}`, body),
  remove: (id: string) => client.delete<{ status: string }>(`/webhooks/${id}`),
  test: (id: string) =>
    client.post<{ status: string; delivery: WebhookDelivery }>(`/webhooks/${id}/test`, {}),
  deliveries: () =>
    client.get<{ status: string; deliveries: WebhookDelivery[] }>('/webhooks/deliveries'),
  events: () => client.get<{ status: string; events: string[] }>('/webhooks/events'),
};

export const inboundHookService = {
  list: () => client.get<{ status: string; hooks: InboundHook[] }>('/hooks'),
  create: (body: {
    slug: string; kind: 'pipeline' | 'agent'; target: string;
    secret?: string; description?: string; pass_payload_as?: string;
  }) => client.post<{ status: string; hook: InboundHook }>('/hooks', body),
  update: (id: string, body: Partial<{
    slug: string; kind: 'pipeline' | 'agent'; target: string;
    secret: string; description: string;
    pass_payload_as: string; active: boolean;
  }>) => client.patch<{ status: string; hook: InboundHook }>(`/hooks/${id}`, body),
  remove: (id: string) => client.delete<{ status: string }>(`/hooks/${id}`),
  // BUG-514: API_BASE_URL is relative ('/api/v1') in the same-origin production
  // build, and this URL is handed to an external caller, so it must be absolute.
  fireUrl: (slug: string) => {
    const path = `${API_BASE_URL}/hooks/fire/${encodeURIComponent(slug)}`;
    if (/^https?:\/\//i.test(path) || typeof window === 'undefined') return path;
    return `${window.location.origin}${path}`;
  },
};

// =============================================================================
// Streaming Pipeline Types & Service
// =============================================================================

export interface StreamPipelineSource {
  type: 'kafka' | 'file_watcher' | 'cdc' | 'websocket' | 'simulated';
  config: Record<string, any>;
}

export interface StreamPipelineSink {
  type: 'sse' | 'database' | 'file' | 'kafka' | 'alert' | 'console';
  config: Record<string, any>;
}

export interface StreamWindowConfig {
  type: 'tumbling' | 'sliding' | 'session' | 'global';
  size_seconds: number;
  slide_seconds?: number;
  gap_seconds?: number;
  late_data_policy: 'drop' | 'update' | 'dead_letter';
  allowed_lateness_seconds?: number;
}

export interface StreamTransform {
  id?: string;
  type: 'filter' | 'map' | 'aggregate' | 'flat_map' | 'key_by';
  description: string;
  config: Record<string, any>;
}

export interface StreamPipelineDef {
  id: string;
  name: string;
  description: string;
  source: StreamPipelineSource;
  event_time_field: string;
  watermark_delay_seconds: number;
  window: StreamWindowConfig;
  transforms: StreamTransform[];
  sinks: StreamPipelineSink[];
  checkpoint_interval_seconds: number;
  status: string;
  created_at: string;
  updated_at?: string;
  tags: string[];
  metrics?: StreamPipelineMetrics;
}

export interface StreamPipelineMetrics {
  pipeline_id: string;
  status: string;
  events_in: number;
  events_out: number;
  events_late: number;
  events_dropped: number;
  events_per_second: number;
  watermark_position: number;
  active_windows: number;
  closed_windows: number;
  last_checkpoint_at?: string;
  uptime_seconds: number;
  errors: string[];
}

export interface StreamTemplate {
  id: string;
  name: string;
  description: string;
  tags: string[];
  pipeline: Omit<StreamPipelineDef, 'id' | 'status' | 'created_at' | 'updated_at' | 'metrics'>;
}

/** Schema field descriptor — drives dynamic form rendering */
export interface SchemaField {
  key: string;
  label: string;
  type: 'text' | 'number' | 'select' | 'alert_rules' | 'agg_fields';
  default?: any;
  required?: boolean;
  help?: string;
  options?: string[];
}

export interface SourceSchema {
  label: string;
  description: string;
  implemented: boolean;
  fields: SchemaField[];
}

export interface SinkSchema {
  label: string;
  description: string;
  implemented: boolean;
  fields: SchemaField[];
  auto_add?: boolean;
}

export interface WindowSchema {
  label: string;
  description: string;
  fields: SchemaField[];
}

export interface TransformSchema {
  label: string;
  description: string;
  fields: SchemaField[];
}

export interface StreamingSchemas {
  sources: Record<string, SourceSchema>;
  sinks: Record<string, SinkSchema>;
  windows: Record<string, WindowSchema>;
  transforms: Record<string, TransformSchema>;
}

export const streamingService = {
  /** List all streaming pipelines */
  async list(): Promise<{ pipelines: StreamPipelineDef[]; total: number }> {
    return client.get('/streaming/pipelines');
  },

  /** Get a single pipeline with metrics */
  async get(pipelineId: string): Promise<StreamPipelineDef> {
    return client.get(`/streaming/pipelines/${encodeURIComponent(pipelineId)}`);
  },

  /** Create a new streaming pipeline */
  async create(pipeline: Omit<StreamPipelineDef, 'id' | 'status' | 'created_at' | 'updated_at' | 'metrics'> | Partial<StreamPipelineDef>): Promise<StreamPipelineDef> {
    return client.post('/streaming/pipelines', pipeline);
  },

  /** Update a pipeline */
  async update(pipelineId: string, updates: Partial<StreamPipelineDef>): Promise<StreamPipelineDef> {
    return client.put(`/streaming/pipelines/${encodeURIComponent(pipelineId)}`, updates);
  },

  /** Delete a pipeline */
  async remove(pipelineId: string): Promise<{ deleted: string }> {
    return client.delete(`/streaming/pipelines/${encodeURIComponent(pipelineId)}`);
  },

  /** Start a pipeline */
  async start(pipelineId: string): Promise<{ status: string; pipeline_id: string }> {
    return client.post(`/streaming/pipelines/${encodeURIComponent(pipelineId)}/start`, {});
  },

  /** Stop a pipeline */
  async stop(pipelineId: string): Promise<{ status: string; pipeline_id: string }> {
    return client.post(`/streaming/pipelines/${encodeURIComponent(pipelineId)}/stop`, {});
  },

  /** Pause a pipeline */
  async pause(pipelineId: string): Promise<{ status: string; pipeline_id: string }> {
    return client.post(`/streaming/pipelines/${encodeURIComponent(pipelineId)}/pause`, {});
  },

  /** Resume a paused pipeline */
  async resume(pipelineId: string): Promise<{ status: string; pipeline_id: string }> {
    return client.post(`/streaming/pipelines/${encodeURIComponent(pipelineId)}/resume`, {});
  },

  /** Get pipeline metrics */
  async metrics(pipelineId: string): Promise<StreamPipelineMetrics> {
    return client.get(`/streaming/pipelines/${encodeURIComponent(pipelineId)}/metrics`);
  },

  /** Get SSE event stream URL */
  streamUrl(pipelineId: string): string {
    return `${API_BASE_URL}/streaming/pipelines/${encodeURIComponent(pipelineId)}/stream`;
  },

  /** Get streaming templates */
  async templates(): Promise<{ templates: StreamTemplate[] }> {
    return client.get('/streaming/templates');
  },

  /** Get available source/sink/window/transform schemas for dynamic forms */
  async schemas(): Promise<StreamingSchemas> {
    return client.get('/streaming/schemas');
  },
};

// =============================================================================
// Financial Audit + HITL (S34/S35)
// =============================================================================

export interface AuditFinding {
  finding_id: string;
  pcaob_standard: string;
  risk_level: 'Low' | 'Medium' | 'High' | 'Critical' | string;
  description: string;
  evidence_payload: Record<string, unknown>;
  requires_human_review: boolean;
}

export interface FinancialAuditReport {
  record_hash: string;
  signature_status: 'signed' | 'unsigned' | string;
  n_findings: number;
  findings: AuditFinding[];
  verify_url?: string;
  dataset_fingerprint?: string;
  materiality_threshold?: number;
  tenant_id?: string;
}

export interface ExceptionQueueView {
  record_hash: string;
  pending: AuditFinding[];
  n_pending: number;
  n_decided: number;
}

/** One ledger entry from GET /audit/ledger/subject/{id} (BUG-159). */
export interface SubjectAuditEntry {
  seq: number;
  kind: string;
  subject_type: string;
  preparer_id: string;
  reviewer_id: string | null;
  cert_hash: string | null;
  input_fingerprint: string | null;
  ts: string;
  record_hash: string;
}

export interface SubjectHistory {
  tenant_id: string;
  subject_id: string;
  count: number;
  audits: SubjectAuditEntry[];
}

export interface HumanOverrideRecord {
  record_hash: string;
  document_type: string;
  signature_status: string;
  human_auditor_id: string;
  finding_id: string;
  approved: boolean;
  verify_url?: string;
}

const _hex64 = (v: string, what: string): string => {
  const ok = sanitizeRecordHash(v);
  if (!ok) throw new Error(`invalid ${what}: expected 64-char sha256 hex`);
  return ok;
};

// BUG-484: the client cannot ask which auth mode the server runs, so the first
// refusal of the open-mode mint is remembered and re-thrown instead of re-sent.
// Every retry in password mode was a certain 422 that still used up one of the
// 10-per-minute auth:<ip> sign-in slots, until real logins from that IP got 429.
let auditorMintRefusal: ApiRequestError | null = null;
const PERMANENT_MINT_REFUSALS = new Set([400, 403, 422]);

export const financialAuditService = {
  /** Mint an open-mode dev/demo token with the auditor role and install it
   *  as the bearer for subsequent calls. In password mode use the real
   *  login flow instead - this is the local/demo path only. */
  // BUG-112: the guard used to be `if (getAuthToken()) return;` -- presence
  // of ANY token (e.g. a real, already-logged-in non-auditor user's session
  // token) skipped minting entirely, so calls proceeded under whatever role
  // the ambient token actually had instead of 'auditor'. Check the role the
  // docstring above actually requires.
  async ensureAuditorToken(userId = 'auditor-demo'): Promise<void> {
    const role = authService.currentUser()?.role;
    if (role === 'auditor' || role === 'admin') return;
    // Minting an auditor token only works in open auth mode. BUG-387: in password
    // mode (production) /auth/token refuses this body, and throwing here aborted every
    // audit action for a signed-in user -- whose own token those routes accept.
    if (auditorMintRefusal) {
      if (getAuthToken()) return;
      throw auditorMintRefusal;
    }
    let resp: { access_token: string };
    try {
      resp = await client.post<{ access_token: string }>('/auth/token', {
        user_id: userId,
        role: 'auditor',
      });
    } catch (err) {
      if (err instanceof ApiRequestError && PERMANENT_MINT_REFUSALS.has(err.status)) {
        auditorMintRefusal = err;
      }
      if (getAuthToken()) return; // keep the user's own session
      throw err;
    }
    setAuthToken(resp.access_token);
  },

  async runAudit(payload: {
    tenant_id: string;
    ledger?: Array<Record<string, unknown>>;
    purchase_orders?: Array<Record<string, unknown>>;
    invoices?: Array<Record<string, unknown>>;
    journal_entries?: Array<Record<string, unknown>>;
    historical_reports?: Array<Record<string, unknown>>;
    // Enables the AS-2201 three-way match (PO ↔ invoice ↔ goods receipt).
    goods_receipts?: Array<Record<string, unknown>>;
    // Enables AS-2401 cutoff testing.
    period_end?: string;
    // AS-1215 audit-identity fields — omit to let the backend apply its
    // documented defaults ("default" / "dataset" / "system") rather than
    // writing a fabricated value into a signed audit record.
    subject_id?: string;
    subject_type?: string;
    preparer_id?: string;
  }): Promise<FinancialAuditReport> {
    return client.post<FinancialAuditReport>('/counterfactual/audit/financial', payload);
  },

  /** Every audit recorded for one subject (model / cohort / applicant) in the
   *  caller's tenant, oldest first. Tenant comes from the JWT server-side. */
  async subjectHistory(subjectId: string): Promise<SubjectHistory> {
    return client.get<SubjectHistory>(
      `/counterfactual/audit/ledger/subject/${encodeURIComponent(subjectId)}`,
    );
  },

  async getExceptions(recordHash: string): Promise<ExceptionQueueView> {
    return client.get<ExceptionQueueView>(
      `/counterfactual/audit/financial/${_hex64(recordHash, 'record_hash')}/exceptions`,
    );
  },

  async decide(
    recordHash: string,
    findingId: string,
    rationale: string,
    approved: boolean,
  ): Promise<HumanOverrideRecord> {
    return client.post<HumanOverrideRecord>(
      `/counterfactual/audit/financial/${_hex64(recordHash, 'record_hash')}/exceptions/${_hex64(findingId, 'finding_id')}/decision`,
      { rationale, approved },
    );
  },

  async verify(recordHash: string): Promise<{ verified: boolean; record_hash: string }> {
    return client.get(`/counterfactual/audit/financial/verify/${_hex64(recordHash, 'record_hash')}`);
  },
};

// =============================================================================
// S41: Supervised self-healing — approval queue
// =============================================================================

/** How long an approval given on a screen holds before the person is asked again. It is sent with the approval, so
 *  the length the person was told before they vouched is the length they grant. */
export const APPROVAL_DAYS = 90;

/** A repair no load can prove by itself, as UASR stores it: one per source and repair, whatever was decided on it. */
export interface RepairProposal {
  id: string;
  source_id: string;
  repair: { type: string; column: string };
  status: NonNullable<HealProposal['status']>;
  /** What happened to the column. */
  summary: string;
  /** What approving it does to the data. */
  effect: string;
  rows_held: number;
  first_seen_at: string | null;
  decided_by: string | null;
  decided_at: string | null;
  expires_at: string | null;
}

export interface PendingRecovery {
  id: string;
  drift_event_id: string;
  source_id: string | null;
  status: string;
  diagnosis: string | null;
  shim_code: string | null;
  /** What approving it does to the data. Null when its code does not say. */
  effect: string | null;
  /** False when there is no repair to approve, only something to know. */
  changes_data: boolean;
  generation_method: string;
  validation_passed: boolean | null;
  post_kl_divergence: number | null;
  decided_by: string | null;
  decision_note: string | null;
  decided_at: string | null;
  created_at: string | null;
  /** Set when this is a proposal: approved, it is proved again on every load and lapses (BUG-727). */
  proposal?: RepairProposal;
}

/** A proposal as an entry of the queue. */
export const asWaiting = (p: RepairProposal): PendingRecovery => ({
  id: p.id, drift_event_id: p.id, source_id: p.source_id, status: p.status, diagnosis: p.summary, shim_code: null,
  effect: p.effect, changes_data: true, generation_method: 'proposal', validation_passed: null,
  post_kl_divergence: null, decided_by: p.decided_by, decision_note: null, decided_at: p.decided_at,
  created_at: p.first_seen_at, proposal: p,
});

type Decidable = Pick<PendingRecovery, 'id' | 'proposal'>;

const decisionPath = ({ id, proposal }: Decidable, decision: 'approve' | 'reject') =>
  `/uasr/${proposal ? 'proposals' : 'recovery'}/${encodeURIComponent(id)}/${decision}`;

export const healingService = {
  /** Every repair that waits for a person: the proposals, then what AURA only guessed. */
  async pending(): Promise<PendingRecovery[]> {
    const [proposals, guesses] = await Promise.all([
      healingService.proposals('pending'),
      client.get<{ pending: PendingRecovery[]; count: number }>('/uasr/recovery/pending'),
    ]);
    return [...proposals.map(asWaiting), ...(guesses.pending ?? [])];
  },

  async proposals(status: RepairProposal['status'] | 'all'): Promise<RepairProposal[]> {
    const res = await client.get<{ proposals: RepairProposal[] }>(`/uasr/proposals?status=${status}&limit=500`);
    return res.proposals ?? [];
  },

  async approve(repair: Decidable, approver: string, note?: string): Promise<{ status: string }> {
    return client.post<{ status: string }>(decisionPath(repair, 'approve'), {
      approver,
      note: note ?? null,
      ...(repair.proposal ? { expires_in_days: APPROVAL_DAYS } : {}),
    });
  },

  async reject(repair: Decidable, approver: string, reason: string): Promise<{ status: string }> {
    return client.post<{ status: string }>(decisionPath(repair, 'reject'), { approver, reason });
  },

  /** End a person's approval of a proposal: the next load that needs the repair is held. Rejects with 409 when there
   *  is no approval left to end. */
  async endApproval(proposalId: string): Promise<{ status: string }> {
    return client.post<{ status: string }>(`/uasr/proposals/${encodeURIComponent(proposalId)}/revoke`, {
      approver: 'ui',
      reason: 'ended on the screen',
    });
  },
};

// =============================================================================
// Exports
// =============================================================================

export { ApiClient };
export default client;
