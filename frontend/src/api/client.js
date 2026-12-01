import axios from 'axios';
import { downloadBlob } from '../utils/download';
import { isSupabaseConfigured, supabase } from '../lib/supabase';

const API_BASE_URL = import.meta.env.VITE_API_BASE_URL || 'http://localhost:8000';

export const apiClient = axios.create({
  baseURL: API_BASE_URL,
  timeout: 30000,
});

apiClient.interceptors.request.use(async (config) => {
  if (isSupabaseConfigured && supabase) {
    const { data } = await supabase.auth.getSession();
    const token = data?.session?.access_token;
    if (token) {
      if (config.headers && typeof config.headers.set === 'function') {
        config.headers.set('Authorization', `Bearer ${token}`);
      } else {
        config.headers = config.headers || {};
        config.headers.Authorization = `Bearer ${token}`;
      }
    }
  }
  return config;
});

apiClient.interceptors.response.use(
  (response) => response,
  (error) => {
    if (error?.response?.status === 401) {
      if (typeof window !== 'undefined' && !window.location.pathname.startsWith('/login')) {
        window.location.href = '/login';
      }
    }
    return Promise.reject(error);
  }
);

async function getCurrentUserId() {
  if (isSupabaseConfigured && supabase) {
    const { data } = await supabase.auth.getSession();
    const uid = data?.session?.user?.id;
    if (uid) return uid;
  }
  return null;
}

function getErrorMessage(err, fallback = 'Request failed') {
  const detail = err?.response?.data?.detail;
  if (typeof detail === 'string' && detail.trim()) {
    return detail;
  }
  if (Array.isArray(detail) && detail.length > 0) {
    return detail.map((item) => item?.msg || JSON.stringify(item)).join('; ');
  }
  return err?.message || fallback;
}

function normalizeFormDetail(form) {
  if (Array.isArray(form?.rows)) {
    return form;
  }
  const statusLabels = {
    present: 'Present',
    absent: 'Absent',
    unclear: 'Unclear',
  };
  const sessionMap = new Map((form?.sessions || []).map((s) => [s.id, s]));
  const openAttendanceIds = new Set((form?.doubts || [])
    .filter((doubt) => !doubt.resolved && doubt.attendance_id)
    .map((doubt) => doubt.attendance_id));
  const rows = (form?.attendance || []).map((att, index) => {
    const session = sessionMap.get(att.session_id);
    const status = statusLabels[att.status] || 'Unclear';
    const confidence = att.confidence ?? 0;
    return {
      id: att.id,
      slNo: att.sl_no ?? index + 1,
      usn: att.student?.usn || '—',
      name: att.student?.name || '—',
      branch: att.student?.branch || '',
      sessionId: att.session_id,
      subjectCode: session?.subject_code || '',
      examDate: session?.exam_date || '',
      status,
      confidence,
      aiNote: att.ai_note || '',
      needsReview: status === 'Unclear' || openAttendanceIds.has(att.id),
    };
  });

  return {
    ...form,
    rows,
  };
}

export async function checkBackendHealth() {
  try {
    const res = await apiClient.get('/health', { timeout: 3000 });
    return { connected: res.data?.status === 'ok', mode: 'live', detail: `FastAPI v${res.data?.version || '1.0'}` };
  } catch {
    return { connected: false, mode: 'offline', detail: 'Backend unreachable' };
  }
}

/**
 * Extract attendance from uploaded Form-B file.
 * Calls live backend POST /api/forms/upload with Gemini Flash vision extraction.
 */
export async function extractFormAttendance({ file }) {
  if (!(file instanceof File)) {
    throw new Error('Please upload a JPG, PNG, or PDF Form-B file to run live extraction.');
  }
  try {
    const formData = new FormData();
    formData.append('file', file);
    const res = await apiClient.post('/api/forms/upload', formData, {
      headers: { 'Content-Type': 'multipart/form-data' },
      timeout: 120000,
    });
    return {
      isMockResult: false,
      sourceLabel: 'Live Gemini Extraction API',
      form: normalizeFormDetail(res.data),
    };
  } catch (err) {
    if (err?.code === 'ECONNABORTED' || err?.code === 'ETIMEDOUT') {
      throw new Error('The upload server did not respond. Try uploading again.');
    }
    throw new Error(getErrorMessage(err, 'Unable to extract attendance from this sheet.'));
  }
}

export async function fetchFormsList(signal) {
  try {
    const res = await apiClient.get('/api/forms', { signal });
    return { isMock: false, data: res.data };
  } catch (err) {
    throw new Error(getErrorMessage(err, 'Unable to load saved forms.'));
  }
}

export async function fetchFormDetail(formId, signal) {
  try {
    const { data } = await apiClient.get(`/api/forms/${formId}`, { signal });
    return normalizeFormDetail(data);
  } catch (err) {
    throw new Error(getErrorMessage(err, 'Unable to load the saved Form-B.'));
  }
}

export async function reviewAttendance(formId, attendanceId, status) {
  try {
    const { data } = await apiClient.patch(`/api/forms/${formId}/attendance/${attendanceId}`, { status });
    return data;
  } catch (err) {
    throw new Error(getErrorMessage(err, 'Unable to save this attendance decision.'));
  }
}

export async function fetchReviewDoubts(formId, signal) {
  try {
    const { data } = await apiClient.get('/api/forms/review-queue', {
      params: { form_id: formId || undefined },
      signal,
    });
    return { isMock: false, data };
  } catch (err) {
    throw new Error(getErrorMessage(err, 'Unable to load review items.'));
  }
}

export async function resolveDoubtDecision(doubtId, resolution) {
  try {
    const res = await apiClient.post(`/api/doubts/${doubtId}/resolve`, { resolution, resolve_related: true });
    return { isMock: false, data: res.data };
  } catch (err) {
    throw new Error(getErrorMessage(err, 'Failed to resolve doubt.'));
  }
}

export async function finalizeFormRequest(formId, includeDetail = false) {
  try {
    const res = await apiClient.post(`/api/forms/${formId}/finalize`, null, {
      params: { include_detail: includeDetail },
    });
    return { isMock: false, data: includeDetail ? normalizeFormDetail(res.data) : res.data };
  } catch (err) {
    throw new Error(getErrorMessage(err, 'Failed to finalize form.'));
  }
}

async function downloadReport(path, params, fallbackFilename, fallbackError) {
  try {
    const res = await apiClient.get(path, {
      responseType: 'blob',
      timeout: 30000,
      params,
    });
    const disposition = res.headers?.['content-disposition'] || '';
    const match = disposition.match(/filename="?([^"]+)"?/i);
    const filename = match?.[1] || fallbackFilename;
    downloadBlob(res.data, filename);
    return { filename };
  } catch (err) {
    if (err?.response?.data instanceof Blob) {
      const detail = await err.response.data.text().then(JSON.parse).catch(() => null);
      throw new Error(getErrorMessage({ response: { data: detail } }, fallbackError));
    }
    throw new Error(getErrorMessage(err, fallbackError));
  }
}

export function exportFormPdf(formId, fallbackFilename, draft = false) {
  return downloadReport(
    `/api/forms/${formId}/export`,
    draft ? { draft: true } : undefined,
    fallbackFilename || `form_b_${formId}${draft ? '_draft' : ''}.pdf`,
    'Failed to export PDF report.',
  );
}

export function exportRoomSession(roomNo, session, format, filename) {
  return downloadReport(
    `/api/summary/room/${encodeURIComponent(roomNo)}/sessions/${encodeURIComponent(session.session_id)}/export`,
    { form_id: session.form_id, format },
    filename,
    'Unable to export this exam session.',
  );
}

export async function fetchSummaryOptions(params, signal) {
  try {
    const res = await apiClient.get('/api/summary/options', { params, signal });
    return res.data;
  } catch (err) {
    throw new Error(getErrorMessage(err, 'Unable to load saved summary options.'));
  }
}

export async function fetchRoomSummary(roomNo, params, signal) {
  try {
    const res = await apiClient.get(`/api/summary/room/${encodeURIComponent(roomNo)}`, { params, signal });
    return { isMock: false, data: res.data };
  } catch (err) {
    throw new Error(getErrorMessage(err, `Unable to load the saved summary for room ${roomNo}.`));
  }
}

export async function fetchBranchSummary(branch, params, signal) {
  try {
    const res = await apiClient.get(`/api/summary/branch/${encodeURIComponent(branch)}`, { params, signal });
    return { isMock: false, data: res.data };
  } catch (err) {
    throw new Error(getErrorMessage(err, `Unable to load the saved summary for branch ${branch}.`));
  }
}

export async function askVeriFormAssistant({ message }) {
  const userId = await getCurrentUserId();
  if (!userId) {
    throw new Error('Please sign in with Supabase to query VeriForm AI.');
  }
  try {
    const res = await apiClient.post(
      '/api/chat',
      { user_id: userId, message },
      { timeout: 30000 }
    );
    const reply = res.data?.[0]?.content;
    return { isMock: false, content: reply || 'No response returned.' };
  } catch (err) {
    throw new Error(getErrorMessage(err, 'Unable to reach VeriForm AI.'));
  }
}
