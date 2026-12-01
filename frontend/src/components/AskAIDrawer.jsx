import React, { useEffect, useRef, useState } from 'react';
import { GripVertical, Paperclip, Send, X } from 'lucide-react';
import AssistantMessage from './AssistantMessage';
import { SparkleIcon } from './Icons';
import { askVeriFormAssistant } from '../api/client';

const QUICK_PROMPTS = [
  'Who was absent in Room CDS 105?',
  'Which entries need review?',
  'Show Cyber Security attendance summary',
];
const DEFAULT_WIDTH = 420;
const MIN_WIDTH = 360;
const MOBILE_BREAKPOINT = 640;

export default function AskAIDrawer({
  open,
  onClose,
  currentSheet,
  openDoubtsCount,
  backendStatus,
  onUploadFile,
}) {
  const fileInputRef = useRef(null);
  const drag = useRef(null);
  const [preferredWidth, setPreferredWidth] = useState(DEFAULT_WIDTH);
  const [viewportWidth, setViewportWidth] = useState(() => window.innerWidth);
  const [messages, setMessages] = useState([
    {
      id: 'welcome',
      role: 'assistant',
      content:
        'Ask about room attendance, absentees, branch totals, or flagged doubts across your Form-B sheets.',
      isMock: !backendStatus?.connected,
    },
  ]);
  const [input, setInput] = useState('');
  const [loading, setLoading] = useState(false);

  useEffect(() => {
    if (!open) return;
    const updateViewport = () => setViewportWidth(window.innerWidth);
    updateViewport();
    window.addEventListener('resize', updateViewport);
    return () => window.removeEventListener('resize', updateViewport);
  }, [open]);

  if (!open) return null;

  const canResize = viewportWidth >= MOBILE_BREAKPOINT;
  const maxWidth = Math.min(viewportWidth - 24, 1200);
  const clampWidth = (width) => Math.min(maxWidth, Math.max(MIN_WIDTH, width));
  const width = canResize ? clampWidth(preferredWidth) : viewportWidth;

  const startResize = (event) => {
    if (!event.isPrimary || event.button !== 0) return;
    event.preventDefault();
    event.currentTarget.focus();
    event.currentTarget.setPointerCapture(event.pointerId);
    drag.current = { pointerId: event.pointerId, x: event.clientX, width };
  };

  const resize = (event) => {
    const start = drag.current;
    if (start?.pointerId === event.pointerId) {
      setPreferredWidth(clampWidth(start.width + start.x - event.clientX));
    }
  };

  const stopResize = (event) => {
    if (drag.current?.pointerId === event.pointerId) drag.current = null;
  };

  const resizeWithKeyboard = (event) => {
    const widths = { ArrowLeft: width + 32, ArrowRight: width - 32, Home: MIN_WIDTH, End: maxWidth };
    if (!Object.hasOwn(widths, event.key)) return;
    event.preventDefault();
    setPreferredWidth(clampWidth(widths[event.key]));
  };

  const sendMessage = async (text) => {
    const trimmed = text.trim();
    if (!trimmed || loading) return;

    const userMsg = { id: `u-${Date.now()}`, role: 'user', content: trimmed };
    setMessages((prev) => [...prev, userMsg]);
    setInput('');
    setLoading(true);

    try {
      const res = await askVeriFormAssistant({
        message: trimmed,
        currentSheet,
        openDoubtsCount,
      });
      setMessages((prev) => [
        ...prev,
        {
          id: `a-${Date.now()}`,
          role: 'assistant',
          content: res.content,
          isMock: res.isMock,
        },
      ]);
    } catch (err) {
      setMessages((prev) => [
        ...prev,
        {
          id: `a-${Date.now()}`,
          role: 'assistant',
          content: err?.message || 'Unable to reach VeriForm AI right now.',
          isMock: false,
        },
      ]);
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="fixed inset-0 z-50 flex justify-end">
      <div
        className="fixed inset-0 bg-[#111827]/25"
        onClick={onClose}
        aria-hidden="true"
      />
      <aside
        className="relative z-10 h-full max-w-full bg-white border-l border-[#E5E7EB] flex flex-col shadow-xl"
        style={{ width }}
        role="dialog"
        aria-modal="true"
        aria-label="Ask VeriForm AI"
      >
        {canResize && (
          <div
            role="separator"
            tabIndex={0}
            aria-label="Resize chat panel"
            aria-orientation="vertical"
            aria-valuemin={MIN_WIDTH}
            aria-valuemax={maxWidth}
            aria-valuenow={width}
            title="Drag to resize chat"
            onPointerDown={startResize}
            onPointerMove={resize}
            onPointerUp={stopResize}
            onPointerCancel={stopResize}
            onLostPointerCapture={stopResize}
            onKeyDown={resizeWithKeyboard}
            className="group absolute inset-y-0 left-0 z-20 flex w-4 -translate-x-1/2 cursor-ew-resize touch-none select-none items-center justify-center focus:outline-none"
          >
            <span className="flex h-10 w-5 shrink-0 items-center justify-center rounded-md border border-[#E5E7EB] bg-white text-[#64748B] shadow-sm group-hover:text-[#293F2D] group-focus-visible:ring-2 group-focus-visible:ring-[#293F2D]">
              <GripVertical aria-hidden="true" className="h-4 w-4" />
            </span>
          </div>
        )}
        {/* Header */}
        <div className="px-5 py-4 border-b border-[#E5E7EB] flex shrink-0 items-center justify-between">
          <div className="flex items-center gap-2.5">
            <span className="w-8 h-8 rounded-[8px] bg-[#293F2D] text-white flex items-center justify-center">
              <SparkleIcon className="w-4 h-4" />
            </span>
            <div>
              <h3 className="text-[14px] font-semibold text-[#111827]">Ask VeriForm AI</h3>
              <p className="text-[11.5px] text-[#64748B]">
                {backendStatus?.connected
                  ? 'Grounded Gemini attendance assistant'
                  : 'Offline · connect backend'}
              </p>
            </div>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close Ask VeriForm AI"
            className="p-1.5 rounded-[8px] text-[#64748B] hover:bg-[#F7F7F5] hover:text-[#111827]"
          >
            <X className="w-4 h-4" />
          </button>
        </div>

        {/* Suggested Queries */}
        <div className="px-5 py-3 bg-[#F7F7F5] border-b border-[#E5E7EB] shrink-0">
          <div className="text-[11px] font-semibold uppercase tracking-[0.06em] text-[#64748B] mb-2">
            Quick questions
          </div>
          <div className="flex flex-wrap gap-1.5">
            {QUICK_PROMPTS.map((q) => (
              <button
                key={q}
                type="button"
                onClick={() => sendMessage(q)}
                className="text-[11.5px] px-2.5 py-1 rounded-full bg-white border border-[#E5E7EB] text-[#111827] hover:border-[#293F2D] transition-colors"
              >
                {q}
              </button>
            ))}
          </div>
        </div>

        {/* Messages */}
        <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain px-5 py-4 space-y-3 bg-[#FAF9F6]">
          {messages.map((m) => (
            <div
              key={m.id}
              className={`flex ${m.role === 'user' ? 'justify-end' : 'justify-start'}`}
            >
              <div
                className={`min-w-0 rounded-[12px] px-3.5 py-2.5 text-[13px] leading-relaxed [overflow-wrap:anywhere] ${
                  m.role === 'user'
                    ? 'max-w-[85%] whitespace-pre-line bg-[#293F2D] text-white'
                    : 'max-w-full bg-white border border-[#E5E7EB] text-[#111827]'
                }`}
              >
                {m.role === 'assistant' ? <AssistantMessage content={m.content} /> : m.content}
              </div>
            </div>
          ))}
          {loading && (
            <div className="flex justify-start">
              <div className="bg-white border border-[#E5E7EB] rounded-[12px] px-3.5 py-2.5 text-[12px] text-[#64748B]">
                Checking Form-B records…
              </div>
            </div>
          )}
        </div>

        {/* Input */}
        <form
          onSubmit={(e) => {
            e.preventDefault();
            sendMessage(input);
          }}
          className="p-4 border-t border-[#E5E7EB] bg-white flex shrink-0 items-center gap-2"
        >
          <input
            ref={fileInputRef}
            type="file"
            accept=".jpg,.jpeg,.png,.pdf,image/jpeg,image/png,application/pdf"
            className="hidden"
            onChange={(e) => {
              const file = e.target.files?.[0];
              if (file && onUploadFile) {
                onUploadFile(file);
              }
              e.target.value = '';
            }}
          />
          <button
            type="button"
            onClick={() => fileInputRef.current?.click()}
            title="Upload Form-B for AI extraction"
            aria-label="Upload Form-B sheet"
            className="h-10 w-10 rounded-[10px] border border-[#E5E7EB] bg-[#FAF9F7] text-[#64748B] hover:text-[#111827] hover:bg-[#F1F0EC] flex items-center justify-center shrink-0 transition-colors"
          >
            <Paperclip className="w-4 h-4" />
          </button>
          <input
            type="text"
            value={input}
            onChange={(e) => setInput(e.target.value)}
            placeholder="Ask about a USN, room, or branch…"
            className="min-w-0 flex-1 h-10 px-3.5 rounded-[10px] border border-[#E5E7EB] bg-[#FAF9F7] text-[13px] text-[#111827] placeholder:text-[#94A3B8] focus:outline-none focus:border-[#293F2D]"
          />
          <button
            type="submit"
            disabled={!input.trim() || loading}
            aria-label="Send query"
            className="h-10 px-3.5 rounded-[10px] bg-[#293F2D] text-white hover:bg-[#203324] disabled:opacity-40 flex items-center justify-center transition-colors"
          >
            <Send className="w-4 h-4" />
          </button>
        </form>
      </aside>
    </div>
  );
}
