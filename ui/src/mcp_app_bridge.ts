/**
 * Zero-dependency SEP-1865 MCP Apps JSON-RPC 2.0 postMessage client.
 *
 * Replaces `@modelcontextprotocol/ext-apps` + `@modelcontextprotocol/sdk` + `zod`
 * (~163 KiB minified) while maintaining 1:1 wire-protocol compatibility with
 * `@modelcontextprotocol/ext-apps@1.7.5` (protocol version `2026-01-26`).
 */

export const LATEST_PROTOCOL_VERSION = '2026-01-26';
const DEFAULT_REQUEST_TIMEOUT_MS = 60_000;
const ERROR_CODE_METHOD_NOT_FOUND = -32601;
const ERROR_CODE_INTERNAL = -32603;
const ERROR_CODE_TIMEOUT = -32001;

export interface AppInfo {
  name: string;
  version: string;
}

export interface AppOptions {
  autoResize?: boolean;
  strict?: boolean;
}

export interface HostContext {
  theme?: 'light' | 'dark' | string;
  locale?: string;
  timeZone?: string;
  displayMode?: string;
  styles?: {
    variables?: Record<string, string | undefined>;
    css?: { fonts?: string };
  };
  containerDimensions?: {
    height?: number;
    maxHeight?: number;
    width?: number;
    maxWidth?: number;
  };
  [key: string]: unknown;
}

export interface RequestOptions {
  timeout?: number;
  signal?: AbortSignal;
  onprogress?: (params: any) => void;
  resetTimeoutOnProgress?: boolean;
}

export interface McpTransport {
  onmessage?: (message: any) => void;
  onerror?: (error: Error) => void;
  onclose?: () => void;
  start(): Promise<void> | void;
  send(message: Record<string, unknown>): Promise<void> | void;
  close(): Promise<void> | void;
}

interface PendingRequest {
  resolve: (value: any) => void;
  reject: (reason: any) => void;
  timeoutMs: number;
  resetTimeoutOnProgress: boolean;
  onprogress?: (params: any) => void;
  armTimeout: () => void;
  timer: ReturnType<typeof setTimeout> | null;
  cleanupAbort: (() => void) | null;
}

interface MessageTargetLike {
  postMessage(message: unknown, targetOrigin: string): void;
}

export class PostMessageTransport implements McpTransport {
  onmessage?: (message: any) => void;
  onerror?: (error: Error) => void;
  onclose?: () => void;

  private readonly _target: MessageTargetLike;
  private readonly _source: unknown;
  private readonly _listener: (ev: MessageEvent) => void;
  private _started = false;

  constructor(target: MessageTargetLike = window.parent, source: unknown = window.parent) {
    this._target = target;
    this._source = source;
    this._listener = (ev: MessageEvent) => {
      if (this._source && ev.source !== this._source) return;
      const data = ev.data;
      if (!data || typeof data !== 'object' || (data as Record<string, unknown>).jsonrpc !== '2.0') {
        return;
      }
      this.onmessage?.(data);
    };
  }

  async start(): Promise<void> {
    if (this._started) return;
    this._started = true;
    window.addEventListener('message', this._listener);
  }

  async send(message: Record<string, unknown>): Promise<void> {
    this._target.postMessage(message, '*');
  }

  async close(): Promise<void> {
    if (this._started) {
      this._started = false;
      window.removeEventListener('message', this._listener);
    }
    this.onclose?.();
  }
}

export class App {
  ontoolinput?: (params: any) => void;
  ontoolinputpartial?: (params: any) => void;
  ontoolresult?: (params: any) => void;
  ontoolcancelled?: (params: any) => void;
  onhostcontextchanged?: (params: any) => void;
  onteardown?: (params: any) => Promise<Record<string, unknown>> | Record<string, unknown>;

  private readonly _appInfo: AppInfo;
  private readonly _capabilities: Record<string, unknown>;
  private readonly _options: AppOptions;
  private _transport: McpTransport | null = null;
  private _initializedSent = false;
  private _nextId = 0;
  private _pending = new Map<string | number, PendingRequest>();
  private _hostCapabilities: Record<string, unknown> | undefined;
  private _hostInfo: AppInfo | undefined;
  private _hostContext: HostContext | undefined;
  private _stopAutoResize: (() => void) | null = null;

  constructor(
    appInfo: AppInfo,
    capabilities: Record<string, unknown> = {},
    options: AppOptions = { autoResize: true },
  ) {
    this._appInfo = appInfo;
    this._capabilities = capabilities;
    this._options = options;
  }

  getHostCapabilities(): Record<string, unknown> | undefined {
    return this._hostCapabilities;
  }

  getHostVersion(): AppInfo | undefined {
    return this._hostInfo;
  }

  getHostContext(): HostContext | undefined {
    return this._hostContext;
  }

  async connect(transport?: McpTransport, options?: RequestOptions): Promise<void> {
    if (this._transport) {
      throw new Error('App is already connected. Call close() before connecting again.');
    }
    const activeTransport = transport ?? new PostMessageTransport(window.parent, window.parent);
    this._transport = activeTransport;
    this._initializedSent = false;
    activeTransport.onmessage = (msg) => this._handleIncoming(msg);
    await activeTransport.start();

    try {
      const result = await this._request(
        'ui/initialize',
        {
          appCapabilities: this._capabilities,
          appInfo: this._appInfo,
          protocolVersion: LATEST_PROTOCOL_VERSION,
        },
        options,
      );
      if (!result || typeof result !== 'object') {
        throw new Error(`Server sent invalid initialize result: ${String(result)}`);
      }
      this._hostCapabilities = result.hostCapabilities;
      this._hostInfo = result.hostInfo;
      this._hostContext = result.hostContext;
      await this._notify('ui/notifications/initialized');
      this._initializedSent = true;
      if (this._options.autoResize !== false) {
        this._stopAutoResize = this._setupSizeChangedNotifications();
      }
    } catch (err) {
      await this.close().catch(() => {});
      throw err;
    }
  }

  async close(): Promise<void> {
    if (this._stopAutoResize) {
      this._stopAutoResize();
      this._stopAutoResize = null;
    }
    const transport = this._transport;
    this._transport = null;
    this._initializedSent = false;

    const closeErr = new Error('MCP Apps transport closed');
    for (const [id, entry] of this._pending.entries()) {
      this._pending.delete(id);
      if (entry.timer !== null) clearTimeout(entry.timer);
      entry.cleanupAbort?.();
      entry.reject(closeErr);
    }

    if (transport) {
      transport.onmessage = undefined;
      await transport.close();
    }
  }

  async callServerTool(
    params: { name: string; arguments?: Record<string, unknown>; _meta?: Record<string, unknown> },
    options?: RequestOptions,
  ): Promise<any> {
    this._assertInitialized('callServerTool');
    if (typeof params === 'string') {
      throw new Error(
        `callServerTool() expects an object as its first argument, but received a string ("${params}").`,
      );
    }
    return this._request('tools/call', params, {
      onprogress: () => {},
      resetTimeoutOnProgress: true,
      ...options,
    });
  }

  async openLink(params: { url: string }, options?: RequestOptions): Promise<{ isError?: boolean }> {
    this._assertInitialized('openLink');
    return this._request('ui/open-link', params, options);
  }

  /**
   * `ui/download-file` (MCP Apps): the host saves the embedded resources (the app sandbox has no
   * `allow-downloads`). Only call it when `getHostCapabilities().downloadFile` is present. The host answers
   * `isError: true` when it refused the download or the user cancelled it.
   */
  async downloadFile(
    params: { contents: Array<{ type: 'resource'; resource: { uri: string; mimeType: string; blob: string } }> },
    options?: RequestOptions,
  ): Promise<{ isError?: boolean }> {
    this._assertInitialized('downloadFile');
    return this._request('ui/download-file', params, options);
  }

  async sendSizeChanged(params: { width?: number; height?: number }): Promise<void> {
    if (!this._transport) return;
    await this._notify('ui/notifications/size-changed', params);
  }

  private _assertInitialized(methodName: string): void {
    if (this._initializedSent) return;
    const msg = `[mcp-app] App.${methodName}() called before connect() completed ui/initialize.`;
    if (this._options.strict) throw new Error(msg);
    console.warn(msg);
  }

  private async _notify(method: string, params?: Record<string, unknown>): Promise<void> {
    if (!this._transport) throw new Error('Not connected');
    const msg: Record<string, unknown> = { jsonrpc: '2.0', method };
    if (params !== undefined) msg.params = params;
    await this._transport.send(msg);
  }

  private _request(
    method: string,
    params?: Record<string, unknown>,
    options?: RequestOptions,
  ): Promise<any> {
    return new Promise((resolve, reject) => {
      const transport = this._transport;
      if (!transport) {
        reject(new Error('Not connected'));
        return;
      }
      if (options?.signal?.aborted) {
        reject(options.signal.reason ?? new Error('Request aborted'));
        return;
      }

      const id = this._nextId++;
      const reqParams = options?.onprogress
        ? {
            ...(params ?? {}),
            _meta: {
              ...((params?._meta as Record<string, unknown> | undefined) ?? {}),
              progressToken: id,
            },
          }
        : params;
      const payload: Record<string, unknown> = { jsonrpc: '2.0', id, method };
      if (reqParams !== undefined) payload.params = reqParams;

      const timeoutMs = options?.timeout ?? DEFAULT_REQUEST_TIMEOUT_MS;
      const entry: PendingRequest = {
        resolve,
        reject,
        timeoutMs,
        resetTimeoutOnProgress: options?.resetTimeoutOnProgress ?? false,
        onprogress: options?.onprogress,
        armTimeout: () => {},
        timer: null,
        cleanupAbort: null,
      };

      const cancel = (reason: unknown, code = ERROR_CODE_TIMEOUT) => {
        if (!this._pending.has(id)) return;
        this._pending.delete(id);
        if (entry.timer !== null) {
          clearTimeout(entry.timer);
          entry.timer = null;
        }
        entry.cleanupAbort?.();
        entry.cleanupAbort = null;
        if (this._transport) {
          const activeTransport = this._transport;
          void Promise.resolve()
            .then(() =>
              activeTransport.send({
                jsonrpc: '2.0',
                method: 'notifications/cancelled',
                params: { requestId: id, reason: String(reason) },
              }),
            )
            .catch(() => {});
        }
        const err =
          reason instanceof Error
            ? reason
            : Object.assign(new Error(String(reason)), { code });
        if ((err as any).code === undefined) (err as any).code = code;
        reject(err);
      };

      entry.armTimeout = () => {
        if (entry.timer !== null) clearTimeout(entry.timer);
        if (timeoutMs > 0 && Number.isFinite(timeoutMs)) {
          entry.timer = setTimeout(() => {
            cancel(new Error(`Request timed out after ${timeoutMs}ms`), ERROR_CODE_TIMEOUT);
          }, timeoutMs);
        }
      };

      if (options?.signal) {
        const onAbort = () => cancel(options.signal?.reason ?? new Error('Request aborted'));
        options.signal.addEventListener('abort', onAbort, { once: true });
        entry.cleanupAbort = () => options.signal?.removeEventListener('abort', onAbort);
      }

      this._pending.set(id, entry);
      entry.armTimeout();

      Promise.resolve()
        .then(() => transport.send(payload))
        .catch((sendErr) => {
        if (!this._pending.has(id)) return;
        this._pending.delete(id);
        if (entry.timer !== null) clearTimeout(entry.timer);
        entry.cleanupAbort?.();
        reject(sendErr);
      });
    });
  }

  private _handleIncoming(msg: any): void {
    if (!msg || typeof msg !== 'object' || msg.jsonrpc !== '2.0') return;
    const hasId = 'id' in msg && msg.id !== undefined && msg.id !== null;
    const hasMethod = typeof msg.method === 'string';

    // Response to one of our outgoing requests
    if (hasId && !hasMethod) {
      const pending = this._pending.get(msg.id);
      if (!pending) return;
      this._pending.delete(msg.id);
      if (pending.timer !== null) clearTimeout(pending.timer);
      pending.cleanupAbort?.();
      if (msg.error) {
        const code = msg.error.code ?? ERROR_CODE_INTERNAL;
        const message = msg.error.message ?? 'Unknown JSON-RPC error';
        const err = Object.assign(new Error(`MCP error ${code}: ${message}`), {
          code,
          data: msg.error.data,
        });
        pending.reject(err);
      } else {
        pending.resolve(msg.result);
      }
      return;
    }

    // Request initiated by the host
    if (hasId && hasMethod) {
      void this._handleHostRequest(msg.id, msg.method, msg.params);
      return;
    }

    // Notification initiated by the host
    if (hasMethod) {
      this._handleHostNotification(msg.method, msg.params);
    }
  }

  private async _handleHostRequest(
    id: string | number,
    method: string,
    params: any,
  ): Promise<void> {
    if (!this._transport) return;
    try {
      if (method === 'ping') {
        await this._transport.send({ jsonrpc: '2.0', id, result: {} });
        return;
      }
      if (method === 'ui/resource-teardown' && this.onteardown) {
        const res = await this.onteardown(params ?? {});
        await this._transport.send({ jsonrpc: '2.0', id, result: res ?? {} });
        return;
      }
      await this._transport.send({
        jsonrpc: '2.0',
        id,
        error: { code: ERROR_CODE_METHOD_NOT_FOUND, message: `Method not found: ${method}` },
      });
    } catch (err: any) {
      const activeTransport = this._transport;
      if (!activeTransport) return;
      await Promise.resolve()
        .then(() =>
          activeTransport.send({
            jsonrpc: '2.0',
            id,
            error: { code: ERROR_CODE_INTERNAL, message: String(err?.message || err) },
          }),
        )
        .catch(() => {});
    }
  }

  private _handleHostNotification(method: string, params: any): void {
    try {
      switch (method) {
        case 'ui/notifications/tool-input':
          this.ontoolinput?.(params);
          break;
        case 'ui/notifications/tool-input-partial':
          this.ontoolinputpartial?.(params);
          break;
        case 'ui/notifications/tool-result':
          this.ontoolresult?.(params);
          break;
        case 'ui/notifications/tool-cancelled':
          this.ontoolcancelled?.(params);
          break;
        case 'ui/notifications/host-context-changed':
          this._hostContext = { ...(this._hostContext ?? {}), ...(params ?? {}) };
          this.onhostcontextchanged?.(params);
          break;
        case 'notifications/progress': {
          const token = params?.progressToken;
          if (token === undefined || token === null) break;
          const pending = this._pending.get(token);
          if (!pending) break;
          if (pending.resetTimeoutOnProgress) {
            pending.armTimeout();
          }
          pending.onprogress?.(params);
          break;
        }
        default:
          break;
      }
    } catch (err) {
      console.error(`[mcp-app] Error in notification handler for ${method}:`, err);
    }
  }

  private _setupSizeChangedNotifications(): (() => void) | null {
    if (
      typeof window === 'undefined' ||
      typeof document === 'undefined' ||
      typeof ResizeObserver === 'undefined' ||
      typeof requestAnimationFrame === 'undefined'
    ) {
      return null;
    }
    let rafId: number | null = null;
    let lastW = 0;
    let lastH = 0;
    const schedule = () => {
      if (rafId !== null) return;
      rafId = requestAnimationFrame(() => {
        rafId = null;
        if (!this._transport) return;
        const root = document.documentElement;
        const prevHeight = root.style.height;
        root.style.height = 'max-content';
        const h = Math.ceil(root.getBoundingClientRect().height);
        root.style.height = prevHeight;
        const w = Math.ceil(window.innerWidth);
        if (w !== lastW || h !== lastH) {
          lastW = w;
          lastH = h;
          void this.sendSizeChanged({ width: w, height: h }).catch(() => {});
        }
      });
    };
    schedule();
    const ro = new ResizeObserver(schedule);
    ro.observe(document.documentElement);
    if (document.body) ro.observe(document.body);
    return () => {
      ro.disconnect();
      if (rafId !== null && typeof cancelAnimationFrame !== 'undefined') {
        cancelAnimationFrame(rafId);
        rafId = null;
      }
    };
  }
}

let hostTheme = '';
const hostColors = new Map<string, string>();
export let themePreference = 'system';
try {
  const saved = localStorage.getItem('concile.theme');
  if (saved === 'light' || saved === 'dark') themePreference = saved;
} catch { /* Storage is optional in embedded apps. */ }

export function chooseTheme(choice: string): void {
  themePreference = choice;
  try { localStorage.setItem('concile.theme', choice); } catch { /* Session only. */ }
  applyDocumentTheme();
}

export function applyDocumentTheme(theme?: string): void {
  if (theme === 'dark' || theme === 'light') hostTheme = theme;
  const root = document.documentElement;
  const system = themePreference === 'system';
  const active = system ? hostTheme : themePreference;
  if (active) root.setAttribute('data-theme', active);
  else root.removeAttribute('data-theme');
  root.style.colorScheme = active;
  for (const [key, value] of hostColors) root.style.setProperty(key, system ? value : '');
}

export function applyHostStyleVariables(
  vars: Record<string, string | undefined>,
  root: HTMLElement = document.documentElement,
): void {
  for (const [key, value] of Object.entries(vars)) {
    if (value === undefined || !key.startsWith('--')) continue;
    if (key.startsWith('--color-')) {
      hostColors.set(key, value);
      if (themePreference !== 'system') continue;
    }
    root.style.setProperty(key, value);
  }
}
