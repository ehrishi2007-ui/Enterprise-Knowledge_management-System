import React, { useState, useEffect, useCallback } from 'react';
import toast from 'react-hot-toast';
import {
  ClipboardList,
  RefreshCw,
  Play,
  Eye,
  Download,
  Clock,
  Calendar,
  AlertTriangle,
  CheckCircle,
  FileText,
  Mail,
  Send,
  History,
} from 'lucide-react';
import api from '../lib/api';
import { Card, Button, Badge, Modal, EmptyState, LoadingSpinner } from '../components/ui';

const pct = (v) => (v != null ? `${(v * 100).toFixed(1)}%` : '—');
const fmtDateTime = (iso) => {
  if (!iso) return '—';
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? String(iso).slice(0, 19) : d.toLocaleString();
};

const statusColor = (status) => {
  if (status === 'completed' || status === 'sent') return 'green';
  if (status === 'failed') return 'red';
  if (status === 'running') return 'blue';
  if (status === 'skipped') return 'orange';
  return 'gray';
};

export default function ReportsPage() {
  const [reports, setReports] = useState([]);
  const [statusData, setStatusData] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const [running, setRunning] = useState(false);
  const [showForceOption, setShowForceOption] = useState(false);
  const [referenceDate, setReferenceDate] = useState('');
  const [lastRunMode, setLastRunMode] = useState({ useLatest: false, date: '' });

  // Preview modal state
  const [previewReport, setPreviewReport] = useState(null);
  const [previewHtml, setPreviewHtml] = useState('');
  const [previewLoading, setPreviewLoading] = useState(false);
  const [downloadingId, setDownloadingId] = useState(null);

  const fetchData = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [reportsRes, statusRes] = await Promise.all([
        api.get('/admin/reports?limit=50'),
        api.get('/admin/reports/status'),
      ]);
      setReports(Array.isArray(reportsRes.data) ? reportsRes.data : []);
      setStatusData(statusRes.data || null);
    } catch {
      setError('Could not load weekly digest reports.');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    fetchData();
  }, [fetchData]);

  const handleRunNow = async (force = false, { useLatest = false, date = referenceDate } = {}) => {
    setRunning(true);
    setLastRunMode({ useLatest, date });
    try {
      const params = new URLSearchParams();
      if (force) params.set('force', 'true');
      if (date) params.set('reference_date', date);
      else if (useLatest) params.set('use_latest_activity', 'true');
      const qs = params.toString();
      const res = await api.post(`/admin/reports/weekly/run${qs ? `?${qs}` : ''}`);
      const data = res.data || {};
      if (data.already_ran || data.status === 'skipped') {
        toast(data.message || 'Weekly digest already ran for this week.', { icon: 'ℹ️' });
        setShowForceOption(true);
      } else {
        toast.success(data.message || 'Weekly digest report generated.');
        setShowForceOption(false);
      }
      await fetchData();
    } catch (err) {
      toast.error(err.response?.data?.detail || 'Failed to generate weekly report.');
    } finally {
      setRunning(false);
    }
  };

  const handleViewHtml = async (report) => {
    setPreviewReport(report);
    setPreviewHtml('');
    setPreviewLoading(true);
    try {
      const res = await api.get(`/admin/reports/${report.id}/html`, { responseType: 'text' });
      setPreviewHtml(res.data || '');
    } catch {
      toast.error('Failed to load HTML report preview.');
      setPreviewReport(null);
    } finally {
      setPreviewLoading(false);
    }
  };

  const triggerBlobDownload = (blob, filename) => {
    const url = window.URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.setAttribute('download', filename);
    document.body.appendChild(link);
    link.click();
    link.remove();
    window.URL.revokeObjectURL(url);
  };

  const handleDownloadPdf = async (report) => {
    setDownloadingId(report.id);
    try {
      const res = await api.get(`/admin/reports/${report.id}/pdf`, { responseType: 'blob' });
      const filename = `weekly_digest_${report.week_key || 'report'}.pdf`;
      triggerBlobDownload(new Blob([res.data], { type: 'application/pdf' }), filename);
    } catch {
      toast.error('Failed to download PDF report.');
    } finally {
      setDownloadingId(null);
    }
  };

  const handleDownloadHtml = () => {
    if (!previewReport || !previewHtml) return;
    const filename = `weekly_digest_${previewReport.week_key || 'report'}.html`;
    triggerBlobDownload(new Blob([previewHtml], { type: 'text/html;charset=utf-8' }), filename);
  };

  const scheduler = statusData?.scheduler;
  const recentRuns = statusData?.recent_job_runs || [];
  const weeklyJob = scheduler?.jobs?.find((j) => j.id === 'weekly_digest');
  const lastRun = recentRuns[0];

  return (
    <div className="space-y-6 pb-12">
      {/* Header */}
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4">
        <div>
          <h1 className="text-2xl font-bold text-[var(--color-text)] flex items-center gap-2">
            <ClipboardList size={22} className="text-teal" />
            Weekly Digest Reports
          </h1>
          <p className="text-xs md:text-sm text-[var(--color-text-secondary)] mt-1">
            Automated weekly operations digest, PDF/HTML archive, and background job history
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <input
            type="date"
            value={referenceDate}
            onChange={(e) => setReferenceDate(e.target.value)}
            title="Optional week end-date to generate from past queries"
            aria-label="Target week end date"
            className="text-xs border border-[var(--color-border)] rounded-lg px-2.5 py-1.5 bg-[var(--color-surface)] text-[var(--color-text)] focus:outline-none focus:ring-2 focus:ring-teal/40"
          />
          <Button onClick={fetchData} variant="secondary" icon={RefreshCw} size="sm" disabled={loading}>
            Refresh
          </Button>
          <Button
            onClick={() => handleRunNow(false, { useLatest: true, date: '' })}
            variant="secondary"
            icon={History}
            size="sm"
            loading={running}
            title="Generate digest anchored to the latest week with logged queries"
          >
            Run Past Week
          </Button>
          {showForceOption && (
            <Button
              onClick={() => handleRunNow(true, lastRunMode)}
              variant="outline"
              size="sm"
              loading={running}
              title="Regenerate this week's report without resending email or webhook"
            >
              Regenerate (No Email)
            </Button>
          )}
          <Button onClick={() => handleRunNow(false)} variant="primary" icon={Play} size="sm" loading={running}>
            {referenceDate ? `Run (${referenceDate})` : 'Run Now'}
          </Button>
        </div>
      </div>

      {/* Overview Cards */}
      <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
        <Card className="p-4 flex flex-col gap-1.5">
          <span className="text-[11px] font-semibold uppercase text-[var(--color-text-secondary)]">
            Scheduler
          </span>
          <div className="flex items-center gap-2">
            <Badge color={scheduler?.running ? 'green' : 'gray'} dot>
              {scheduler?.running ? 'Running' : scheduler?.enabled ? 'Standby' : 'Disabled'}
            </Badge>
          </div>
          <span className="text-xs text-[var(--color-text-secondary)]">
            Cron: {scheduler?.weekly_cron || '—'} ({scheduler?.timezone || 'UTC'})
          </span>
        </Card>

        <Card className="p-4 flex flex-col gap-1.5">
          <span className="text-[11px] font-semibold uppercase text-[var(--color-text-secondary)]">
            Next Scheduled Run
          </span>
          <p className="text-sm font-bold text-[var(--color-text)] flex items-center gap-1.5">
            <Calendar size={15} className="text-teal shrink-0" />
            <span className="truncate">
              {weeklyJob?.next_run_time ? fmtDateTime(weeklyJob.next_run_time) : 'Manual / Disabled'}
            </span>
          </p>
          <span className="text-xs text-[var(--color-text-secondary)]">
            Daily alerts: {scheduler?.daily_alert_enabled ? scheduler.daily_alert_cron : 'Off'}
          </span>
        </Card>

        <Card className="p-4 flex flex-col gap-1.5">
          <span className="text-[11px] font-semibold uppercase text-[var(--color-text-secondary)]">
            Reports Archived
          </span>
          <p className="text-2xl font-extrabold text-[var(--color-text)]">{reports.length}</p>
          <span className="text-xs text-[var(--color-text-secondary)]">
            Latest week: {reports[0]?.week_key || '—'}
          </span>
        </Card>

        <Card className="p-4 flex flex-col gap-1.5">
          <span className="text-[11px] font-semibold uppercase text-[var(--color-text-secondary)]">
            Last Job Run
          </span>
          <div className="flex items-center gap-2">
            {lastRun ? (
              <Badge color={statusColor(lastRun.status)} dot>
                {lastRun.status}
              </Badge>
            ) : (
              <span className="text-sm font-semibold text-[var(--color-text-secondary)]">None yet</span>
            )}
          </div>
          <span className="text-xs text-[var(--color-text-secondary)] truncate">
            {lastRun ? `${lastRun.job_name} · ${fmtDateTime(lastRun.started_at)}` : 'Trigger with "Run Now"'}
          </span>
        </Card>
      </div>

      {/* Error State */}
      {error && (
        <Card className="p-4 border-red-500/30 bg-red-500/5 flex items-center justify-between gap-4">
          <div className="flex items-center gap-2 text-sm text-red-600 dark:text-red-400">
            <AlertTriangle size={16} />
            <span>{error}</span>
          </div>
          <Button onClick={fetchData} variant="secondary" size="sm">
            Retry
          </Button>
        </Card>
      )}

      {/* Past Reports Table */}
      <Card>
        <div className="px-5 py-4 border-b border-[var(--color-border)] flex items-center justify-between">
          <div>
            <h2 className="text-base font-semibold text-[var(--color-text)]">Report History</h2>
            <p className="text-xs text-[var(--color-text-secondary)]">
              Inspect HTML digests or download PDF copies for past weeks
            </p>
          </div>
        </div>

        {loading ? (
          <LoadingSpinner message="Loading report history..." />
        ) : reports.length === 0 ? (
          <EmptyState
            icon={ClipboardList}
            title="No weekly reports yet"
            description="Generate your first weekly operations digest now or wait for the scheduled Monday run."
            action={() => handleRunNow(false)}
            actionLabel="Run Weekly Digest Now"
          />
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-left border-collapse text-sm">
              <thead>
                <tr className="border-b border-[var(--color-border)] text-xs uppercase text-[var(--color-text-secondary)] bg-[var(--color-surface-alt)]/50">
                  <th className="py-3 px-4 font-semibold">Week &amp; Period</th>
                  <th className="py-3 px-4 font-semibold">Key Highlights</th>
                  <th className="py-3 px-4 font-semibold">Executive Summary</th>
                  <th className="py-3 px-4 font-semibold">Delivery</th>
                  <th className="py-3 px-4 font-semibold text-right">Actions</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-[var(--color-border)]">
                {reports.map((report) => {
                  const h = report.highlights || {};
                  const alertCnt = h.threshold_alerts_count || 0;
                  return (
                    <tr key={report.id} className="hover:bg-[var(--color-surface-alt)]/40 transition-colors">
                      <td className="py-3.5 px-4 align-top whitespace-nowrap">
                        <div className="flex items-center gap-2">
                          <Badge color="teal" size="sm">{report.week_key}</Badge>
                        </div>
                        <p className="text-xs text-[var(--color-text-secondary)] mt-1">
                          {report.period_label || '—'}
                        </p>
                        <p className="text-[11px] text-[var(--color-text-secondary)] mt-0.5 flex items-center gap-1">
                          <Clock size={11} />
                          {fmtDateTime(report.created_at)}
                        </p>
                      </td>

                      <td className="py-3.5 px-4 align-top whitespace-nowrap text-xs space-y-1">
                        <div className="text-[var(--color-text)] font-medium">
                          Queries: <span className="font-bold">{h.total_queries ?? 0}</span> · Cache: <span className="font-bold">{pct(h.cache_hit_rate)}</span>
                        </div>
                        <div className="text-[var(--color-text-secondary)]">
                          Faithfulness: {pct(h.faithfulness)} · Errors: {pct(h.error_rate)}
                        </div>
                        <div>
                          {alertCnt > 0 ? (
                            <Badge color="red" size="sm">{alertCnt} alert{alertCnt > 1 ? 's' : ''}</Badge>
                          ) : (
                            <Badge color="green" size="sm">0 alerts</Badge>
                          )}
                        </div>
                      </td>

                      <td className="py-3.5 px-4 align-top max-w-md">
                        <p className="text-xs text-[var(--color-text)] line-clamp-2">
                          {report.executive_summary || 'No summary stored.'}
                        </p>
                        <div className="mt-1.5">
                          <Badge color={report.summary_source === 'gemini' ? 'purple' : 'gray'} size="sm">
                            {report.summary_source === 'gemini' ? 'Gemini Summary' : 'Fallback Summary'}
                          </Badge>
                        </div>
                      </td>

                      <td className="py-3.5 px-4 align-top whitespace-nowrap">
                        <div className="flex flex-col gap-1">
                          <Badge color={statusColor(report.email_status)} size="sm">
                            <Mail size={11} /> Email: {report.email_status || 'skipped'}
                          </Badge>
                          <Badge color={statusColor(report.webhook_status)} size="sm">
                            <Send size={11} /> Webhook: {report.webhook_status || 'skipped'}
                          </Badge>
                        </div>
                      </td>

                      <td className="py-3.5 px-4 align-top text-right whitespace-nowrap">
                        <div className="inline-flex items-center gap-2">
                          <Button
                            onClick={() => handleViewHtml(report)}
                            variant="secondary"
                            size="sm"
                            icon={Eye}
                          >
                            View
                          </Button>
                          <Button
                            onClick={() => handleDownloadPdf(report)}
                            variant="outline"
                            size="sm"
                            icon={Download}
                            loading={downloadingId === report.id}
                          >
                            PDF
                          </Button>
                        </div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </Card>

      {/* Recent Job Runs */}
      <Card>
        <div className="px-5 py-4 border-b border-[var(--color-border)]">
          <h2 className="text-base font-semibold text-[var(--color-text)]">Recent Job Runs</h2>
          <p className="text-xs text-[var(--color-text-secondary)]">
            Execution log for scheduled and manual digest / threshold-alert runs
          </p>
        </div>

        {recentRuns.length === 0 ? (
          <div className="p-6 text-center text-xs text-[var(--color-text-secondary)]">
            No background job executions recorded yet.
          </div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-left border-collapse text-xs">
              <thead>
                <tr className="border-b border-[var(--color-border)] uppercase text-[var(--color-text-secondary)] bg-[var(--color-surface-alt)]/50">
                  <th className="py-2.5 px-4 font-semibold">Job</th>
                  <th className="py-2.5 px-4 font-semibold">Run Key</th>
                  <th className="py-2.5 px-4 font-semibold">Trigger</th>
                  <th className="py-2.5 px-4 font-semibold">Status</th>
                  <th className="py-2.5 px-4 font-semibold">Started</th>
                  <th className="py-2.5 px-4 font-semibold">Notes / Error</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-[var(--color-border)]">
                {recentRuns.map((run) => (
                  <tr key={run.id} className="hover:bg-[var(--color-surface-alt)]/40">
                    <td className="py-2.5 px-4 font-medium text-[var(--color-text)]">{run.job_name}</td>
                    <td className="py-2.5 px-4 font-mono text-[var(--color-text-secondary)]">{run.run_key}</td>
                    <td className="py-2.5 px-4 capitalize text-[var(--color-text-secondary)]">{run.trigger_type}</td>
                    <td className="py-2.5 px-4">
                      <Badge color={statusColor(run.status)} size="sm">{run.status}</Badge>
                    </td>
                    <td className="py-2.5 px-4 text-[var(--color-text-secondary)]">{fmtDateTime(run.started_at)}</td>
                    <td className="py-2.5 px-4 text-[var(--color-text-secondary)] max-w-xs truncate">
                      {run.error ? (
                        <span className="text-red-500">{run.error}</span>
                      ) : run.details?.reason ? (
                        run.details.reason
                      ) : run.status === 'completed' ? (
                        <span className="inline-flex items-center gap-1 text-emerald-600 dark:text-emerald-400">
                          <CheckCircle size={12} /> OK
                        </span>
                      ) : (
                        '—'
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Card>

      {/* HTML Report Preview Modal */}
      <Modal
        isOpen={Boolean(previewReport)}
        onClose={() => setPreviewReport(null)}
        title={previewReport ? `Weekly Digest Preview — ${previewReport.week_key}` : 'Report Preview'}
        size="full"
        footer={
          <>
            <Button onClick={handleDownloadHtml} variant="secondary" icon={FileText} size="sm" disabled={!previewHtml}>
              Download HTML
            </Button>
            {previewReport && (
              <Button
                onClick={() => handleDownloadPdf(previewReport)}
                variant="primary"
                icon={Download}
                size="sm"
                loading={downloadingId === previewReport.id}
              >
                Download PDF
              </Button>
            )}
            <Button onClick={() => setPreviewReport(null)} variant="ghost" size="sm">
              Close
            </Button>
          </>
        }
      >
        {previewLoading ? (
          <LoadingSpinner message="Loading HTML report..." />
        ) : (
          <iframe
            srcDoc={previewHtml}
            sandbox=""
            title="Weekly Digest Preview"
            className="w-full h-[72vh] rounded-lg border border-[var(--color-border)] bg-white"
          />
        )}
      </Modal>
    </div>
  );
}
