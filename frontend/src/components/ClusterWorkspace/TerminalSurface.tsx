import React, { useEffect, useRef, useState } from 'react';
import { Alert, Box } from '@mui/material';
import { Terminal } from '@xterm/xterm';
import { FitAddon } from '@xterm/addon-fit';
import '@xterm/xterm/css/xterm.css';
import { apiUrl } from '../../config/api';
import { errorMessage, request } from './api';

export interface TerminalStatusFrame {
  type?: string;
  status?: string;
  idleDeadline?: string;
  idleDeadlineTs?: number;
  remainingSeconds?: number;
  code?: string;
  message?: string;
}

export interface QueuedCommand {
  seq: number;
  command: string;
}

interface TerminalSurfaceProps {
  path?: string;
  ticketPath?: string;
  wsPath?: string;
  shell?: 'bash' | 'sh';
  bannerLines?: string[];
  commandQueue?: QueuedCommand | null;
  visible?: boolean;
  height?: string | number;
  onStatus?: (frame: TerminalStatusFrame) => void;
  onDisconnect: (reason?: string) => void;
}

export default function TerminalSurface({
  path,
  ticketPath,
  wsPath,
  shell,
  bannerLines,
  commandQueue,
  visible = true,
  height,
  onStatus,
  onDisconnect,
}: TerminalSurfaceProps) {
  const host = useRef<HTMLDivElement>(null);
  const fitRef = useRef<FitAddon | null>(null);
  const termRef = useRef<Terminal | null>(null);
  const disposedRef = useRef(false);
  const disconnect = useRef(onDisconnect);
  const statusCb = useRef(onStatus);
  const bannerLinesRef = useRef(bannerLines);
  const sendRef = useRef<((data: object) => void) | null>(null);
  const bannerShownRef = useRef(false);
  disconnect.current = onDisconnect;
  statusCb.current = onStatus;
  bannerLinesRef.current = bannerLines;
  const [error, setError] = useState('');

  const resolvedTicketUrl =
    ticketPath || (path ? `${path}/ticket${shell ? `?shell=${encodeURIComponent(shell)}` : ''}` : '');
  const resolvedWsPath = wsPath || (path ? `${path}/attach` : '');

  useEffect(() => {
    if (!visible) return;
    const raf = window.requestAnimationFrame(() => {
      if (disposedRef.current || !host.current || !fitRef.current) return;
      if (host.current.offsetWidth <= 0 || host.current.offsetHeight <= 0) return;
      try {
        fitRef.current.fit();
        termRef.current?.focus();
      } catch {
        // Ignore transient viewport layout fit races
      }
    });
    return () => window.cancelAnimationFrame(raf);
  }, [visible, height]);

  useEffect(() => {
    if (!commandQueue || !commandQueue.command || !sendRef.current) return;
    const text = commandQueue.command.endsWith('\n') ? commandQueue.command : `${commandQueue.command}\n`;
    sendRef.current({ type: 'input', data: text });
  }, [commandQueue]);

  useEffect(() => {
    if (!host.current || !resolvedTicketUrl || !resolvedWsPath) return;
    disposedRef.current = false;
    bannerShownRef.current = false;
    setError('');
    const abort = new AbortController();
    const term = new Terminal({
      cursorBlink: true,
      scrollback: 2000,
      screenReaderMode: false,
      fontSize: 13.5,
      fontFamily: '"JetBrains Mono", "Fira Code", Menlo, Monaco, "Courier New", monospace',
      theme: { background: '#09090b', foreground: '#f1f5f9', cursor: '#60a5fa' },
    });
    const fit = new FitAddon();
    termRef.current = term;
    fitRef.current = fit;
    term.loadAddon(fit);
    term.open(host.current);

    const core = (term as unknown as {
      _core?: {
        viewport?: { syncScrollArea?: (...args: unknown[]) => void };
        _renderService?: { _renderer?: { value?: unknown } };
      };
    })._core;
    if (core?.viewport?.syncScrollArea) {
      const origSyncScrollArea = core.viewport.syncScrollArea.bind(core.viewport);
      core.viewport.syncScrollArea = (...args: unknown[]) => {
        if (disposedRef.current || !core._renderService?._renderer?.value) return;
        try {
          origSyncScrollArea(...args);
        } catch {
          // Ignore xterm Viewport.syncScrollArea race when renderer is disposing
        }
      };
    }

    const safeFit = () => {
      if (disposedRef.current || !host.current) return;
      if (core && !core._renderService?._renderer?.value) return;
      if (host.current.offsetWidth <= 0 || host.current.offsetHeight <= 0) return;
      try {
        fit.fit();
      } catch {
        // Ignore xterm viewport sync race when hidden/disposing
      }
    };
    safeFit();
    const initRaf = window.requestAnimationFrame(safeFit);

    if (bannerLinesRef.current?.length && !bannerShownRef.current) {
      bannerShownRef.current = true;
      bannerLinesRef.current.forEach((line) => term.writeln(line));
    }

    let socket: WebSocket | undefined;
    let attached = false;
    let exitedCleanly = false;
    function send(data: object) {
      if (attached && socket?.readyState === WebSocket.OPEN) {
        socket.send(JSON.stringify(data));
      }
    }
    sendRef.current = send;

    const keypress = term.onData((data) => send({ type: 'input', data }));
    const resize = term.onResize(({ cols, rows }) =>
      send({ type: 'resize', cols: Math.min(cols, 500), rows: Math.min(rows, 500) })
    );
    const observer = new ResizeObserver(() => safeFit());
    observer.observe(host.current);

    async function connect() {
      const { ticket } = await request<{ ticket: string }>(resolvedTicketUrl, {
        method: 'POST',
        signal: abort.signal,
      });
      if (abort.signal.aborted) return;
      const url = new URL(apiUrl(resolvedWsPath), window.location.origin);
      url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:';
      socket = new WebSocket(url.toString(), ['tesserak.terminal.v1', `ticket.${ticket}`]);
      socket.binaryType = 'arraybuffer';
      socket.onopen = () => {
        if (socket?.protocol !== 'tesserak.terminal.v1') {
          setError('The terminal protocol was not accepted.');
          socket?.close();
          return;
        }
        attached = true;
        statusCb.current?.({ type: 'status', status: 'connected' });
        send({ type: 'resize', cols: Math.min(term.cols, 500), rows: Math.min(term.rows, 500) });
        term.focus();
      };
      socket.onmessage = (event) => {
        if (abort.signal.aborted) return;
        if (event.data instanceof ArrayBuffer) {
          term.write(new Uint8Array(event.data));
          return;
        }
        try {
          const frame = JSON.parse(event.data) as TerminalStatusFrame & { data?: string };
          if (frame.type === 'output' && typeof frame.data === 'string') {
            term.write(frame.data);
          } else if (frame.type === 'status') {
            if (frame.code === 'SHELL_EXITED' || frame.status === 'exited') {
              exitedCleanly = true;
              setError('');
            }
            statusCb.current?.(frame);
          } else if (frame.type === 'error') {
            if (frame.code === 'SHELL_EXITED') {
              exitedCleanly = true;
              setError('');
              statusCb.current?.(frame);
              return;
            }
            const msg = typeof frame.message === 'string' ? frame.message : 'Terminal stream failed.';
            setError(msg);
            if (frame.code === 'IDLE_EXPIRED' || frame.code === 'SESSION_GONE') {
              statusCb.current?.(frame);
            }
          }
        } catch {
          setError('Invalid terminal stream response.');
          socket?.close();
        }
      };
      socket.onerror = () => {
        if (!exitedCleanly) {
          setError('Could not establish the terminal stream. Check WebSocket connectivity and reconnect.');
        }
      };
      socket.onclose = (event) => {
        attached = false;
        sendRef.current = null;
        if (!abort.signal.aborted) {
          const cleanExit = exitedCleanly || event.wasClean || event.code === 1000;
          disconnect.current(
            cleanExit ? undefined : 'Terminal connection interrupted. Check session status and reconnect.'
          );
        }
      };
    }

    connect().catch((err) => {
      if (!abort.signal.aborted) disconnect.current(errorMessage(err));
    });

    return () => {
      disposedRef.current = true;
      window.cancelAnimationFrame(initRaf);
      abort.abort();
      sendRef.current = null;
      fitRef.current = null;
      termRef.current = null;
      observer.disconnect();
      keypress.dispose();
      resize.dispose();
      if (core?.viewport) {
        core.viewport.syncScrollArea = () => {};
      }
      if (socket) {
        socket.onopen = null;
        socket.onclose = null;
        socket.onmessage = null;
        socket.onerror = null;
        socket.close();
      }
      try {
        term.dispose();
      } catch {
        // Ignore already-disposed terminal instances
      }
    };
  }, [resolvedTicketUrl, resolvedWsPath]);

  return (
    <>
      {error && (
        <Alert severity="error" sx={{ mb: 1 }}>
          {error}
        </Alert>
      )}
      <Box
        ref={host}
        role="region"
        aria-label="Interactive toolbox terminal"
        sx={{
          bgcolor: '#09090b',
          p: 1,
          borderRadius: 1.5,
          border: '1px solid rgba(37, 99, 235, 0.35)',
          height: height || 'min(58vh, 560px)',
          minHeight: 220,
        }}
      />
    </>
  );
}
