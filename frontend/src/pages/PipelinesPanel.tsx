import React, { useState, useEffect, useCallback, useId, useRef } from 'react';
import { RefreshCw, Settings } from 'lucide-react';
import { type PageType } from '../lib/pageTypes';
import {
  APPROVAL_DAYS,
  etlService,
  fetchProtectedFile,
  pipelineService,
  uploadService,
  type ETLColumnSchema,
  type ETLTransformStep,
  type ETLSourcePreview,
  type ETLExecutionResult,
  type PipelineDef,
  type PipelineRunResult,
  type PipelineListItem,
  type PipelineHealSummary,
  type HealProposal,
} from '../services/api';
import PipelineMonitor, { type PipelineRunSummary } from '../components/PipelineMonitor';
import { EndApproval } from '../workbench/EndApproval';
import { localDay, repairMade, UNIT_VOUCH } from '../workbench/healing';
import { Button } from '@/components/ui-kit/button';
import { EmptyState } from '@/components/ui-kit/empty-state';
import { cn } from '@/lib/cn';
import { useToast } from '../contexts/ToastContext';

/* ================================================================
   Types
   ================================================================ */

type TransformType = ETLTransformStep['type'];

const TRANSFORM_TYPES: { value: TransformType; label: string; icon: string }[] = [
  { value: 'filter',       label: 'Filter Rows',     icon: 'FI' },
  { value: 'sort',         label: 'Sort',             icon: 'SO' },
  { value: 'drop_columns', label: 'Drop Columns',     icon: 'DR' },
  { value: 'rename_columns', label: 'Rename Columns', icon: 'RN' },
  { value: 'add_column',   label: 'Add Column',       icon: '+C' },
  { value: 'aggregate',    label: 'Aggregate',        icon: 'AG' },
  { value: 'deduplicate',  label: 'Deduplicate',      icon: 'DD' },
  { value: 'cast_type',    label: 'Cast Type',        icon: 'CT' },
  { value: 'fill_missing', label: 'Fill Missing',     icon: 'FM' },
  { value: 'limit',        label: 'Keep First Rows',  icon: 'LI' },
  { value: 'custom_sql',   label: 'Custom SQL',       icon: 'SQL' },
];

/** Steps that only the AI writes. The builder runs them and shows what they do, without a form. */
const AI_ONLY_STEPS: Partial<Record<TransformType, string>> = { join: 'Join', window: 'Window Function', pivot: 'Pivot', unpivot: 'Unpivot' };

const DEST_FORMATS = [
  { value: 'csv',     label: 'CSV',     icon: 'CSV' },
  { value: 'parquet', label: 'Parquet', icon: 'PQ'  },
  { value: 'json',    label: 'JSON',    icon: '{ }' },
];

/* ================================================================
   Pipeline Templates
   ================================================================ */

interface PipelineTemplate {
  name: string;
  description: string;
  icon: string;
  prompt: string;
  tags: string[];
}

const PIPELINE_TEMPLATES: PipelineTemplate[] = [
  {
    name: 'Clean & Deduplicate',
    description: 'Remove duplicates and fill missing values for a clean dataset',
    icon: 'CLN',
    prompt: 'Remove all duplicate rows, fill missing values with appropriate defaults, and export as CSV',
    tags: ['cleaning', 'dedup'],
  },
  {
    name: 'Top-N Analysis',
    description: 'Filter and sort to find the top N records by a metric',
    icon: 'TOP',
    prompt: 'Sort by the main numeric column descending, take the top 100 rows, and export as CSV',
    tags: ['analysis', 'ranking'],
  },
  {
    name: 'Aggregate Summary',
    description: 'Group data by category and compute summary statistics',
    icon: 'AGG',
    prompt: 'Group by the first text/category column, compute COUNT, SUM, and AVG of all numeric columns, and export as CSV',
    tags: ['aggregation', 'summary'],
  },
  {
    name: 'Column Cleanup',
    description: 'Drop unnecessary columns, rename for clarity, and cast types',
    icon: 'SCH',
    prompt: 'Drop any columns that look like IDs or internal fields, rename remaining columns to clean snake_case names, and export as CSV',
    tags: ['schema', 'rename'],
  },
  {
    name: 'Date Filter',
    description: 'Filter records within a specific date range',
    icon: 'DT',
    prompt: 'Filter rows where the date column is within the last 30 days, sort by date descending, and export as CSV',
    tags: ['filter', 'date'],
  },
  {
    name: 'Format Conversion',
    description: 'Convert a file from one format to another with no transforms',
    icon: 'CVT',
    prompt: 'Read the file and export as Parquet format with no transformations',
    tags: ['convert', 'export'],
  },
];

interface PipelinesPanelProps {
  setCurrentPage?: (page: PageType) => void;
}

/* ================================================================
   Style tokens — shared Tailwind class strings composed from the
   frontend/CLAUDE.md token vocabulary (bg-card / bg-secondary /
   border-border, text-text-secondary / text-text-tertiary /
   text-card-foreground, signal/info/warn/danger accents). Kept as
   module-scope constants so the JSX below stays readable across the
   many repeated card/chip/table shapes in this panel.
   ================================================================ */

const SECTION_HEADER = 'flex flex-wrap items-center gap-2 border-b border-border pb-2';
const SECTION_TITLE = 'text-sm font-semibold text-card-foreground';
const STEP_BADGE = 'flex size-5 shrink-0 items-center justify-center rounded-none border border-primary/40 bg-primary/10 font-mono text-2xs font-bold text-primary';
const STEP_COUNT = 'ml-auto font-mono text-2xs text-text-tertiary';
const FORM_LABEL = 'mb-1.5 block font-mono text-2xs font-semibold uppercase tracking-wide text-text-tertiary';
const FIELD_LABEL = 'font-mono text-2xs font-semibold text-text-tertiary';
const INPUT = 'w-full rounded-none border border-border bg-secondary px-3 py-2 text-sm text-card-foreground outline-none placeholder:text-text-tertiary focus:border-primary';
const INPUT_SM = 'w-full rounded-none border border-border bg-secondary px-2 py-1.5 text-xs text-card-foreground outline-none placeholder:text-text-tertiary focus:border-primary';
const SELECT = `${INPUT} cursor-pointer`;
const TEXTAREA = `${INPUT} resize-y leading-relaxed`;
const CONFIG_FIELD = 'flex flex-col gap-1.5';
const CONFIG_ROW = 'flex flex-wrap gap-3';
const CHIP = 'inline-flex items-center gap-1 rounded-none border border-border bg-card px-2 py-0.5 font-mono text-2xs text-text-secondary';
const CHIP_OUTPUT = 'inline-flex items-center gap-1 rounded-none border border-primary/40 bg-primary/10 px-2 py-0.5 font-mono text-2xs text-primary';
const STAT = 'text-sm text-text-secondary';
const STAT_MUTED = 'text-xs text-text-tertiary';
const ERROR_BANNER = 'flex items-center gap-2 rounded-none border border-danger/40 bg-danger/10 px-4 py-2.5 font-mono text-xs text-danger';
const RESULT_WRAP = 'rounded-none border border-border bg-secondary';
const RESULT_HEADER = 'flex flex-wrap items-center justify-between gap-3 border-b border-border bg-card px-4 py-2.5';
const TABLE_WRAP = 'max-h-[280px] overflow-auto rounded-none border border-border';
const TABLE = 'w-full border-collapse text-xs';
const TH = 'whitespace-nowrap border-b border-border bg-card px-3 py-2 text-left font-mono text-2xs font-semibold uppercase tracking-wide text-text-tertiary';
const TH_RESULT = 'whitespace-nowrap border-b border-primary/30 bg-primary/10 px-3 py-2 text-left font-mono text-2xs font-semibold uppercase tracking-wide text-primary';
const TD = 'border-b border-border px-3 py-2 font-mono text-text-secondary';
const TAB_BASE = 'rounded-none border px-3 py-1.5 font-mono text-2xs font-semibold uppercase tracking-wide transition-colors';
const TAB_ACTIVE = 'border-primary/40 bg-primary/10 text-primary';
const TAB_INACTIVE = 'border-transparent text-text-tertiary hover:bg-accent hover:text-text-secondary';
const FORMAT_BASE = 'flex items-center gap-1.5 rounded-none border border-border bg-card px-3 py-1.5 font-mono text-xs font-bold text-text-tertiary transition-colors hover:text-text-secondary';
const FORMAT_ACTIVE = 'border-primary/40 bg-primary/10 text-primary';
const ADD_STEP_BTN = 'flex flex-col items-center gap-1 rounded-none border border-border bg-card px-2 py-2.5 font-mono text-2xs text-text-secondary transition-colors hover:border-primary/40 hover:bg-primary/10 hover:text-primary';
const COL_TOGGLE_BASE = 'rounded-none border border-border bg-card px-2 py-0.5 font-mono text-2xs text-text-tertiary outline-none transition-colors hover:border-primary/40 hover:text-text-secondary focus-visible:border-ring focus-visible:ring-[3px] focus-visible:ring-ring/50';
const COL_TOGGLE_ACTIVE = 'border-primary/40 bg-primary/10 text-primary';
const TEMPLATE_CARD = 'flex flex-col gap-2 rounded-none border border-border bg-secondary p-4 text-left transition-colors hover:border-primary/40 hover:bg-primary/10';

function resultStatusClass(status: string | null): string {
  if (status === 'success') return 'text-signal';
  // ADR-002 phase 2b: a degraded run wrote its sink but held rows aside or raised an alert.
  if (status === 'degraded') return 'text-warn';
  if (status === 'error' || status === 'failed') return 'text-danger';
  return 'text-card-foreground';
}

/** A degraded run wrote its sink: it is not a failure, and re-running it into an
 *  append sink would write its rows twice. */
function runTitle(status: string | undefined, previewOnly = false): string {
  if (previewOnly) return 'Preview Result';
  if (status === 'success') return 'Pipeline Complete';
  if (status === 'degraded') return 'Pipeline Complete — Needs Review';
  return 'Pipeline Failed';
}

function savedStatusClass(status: string): string {
  switch (status) {
    case 'active':
    case 'success': return 'border-signal/40 bg-signal/10 text-signal';
    case 'inactive':
    case 'degraded': return 'border-warn/40 bg-warn/10 text-warn';
    case 'error':
    case 'failed': return 'border-danger/40 bg-danger/10 text-danger';
    default: return 'border-border bg-card text-text-tertiary';
  }
}

/* ================================================================
   Main Component
   ================================================================ */

const PipelinesPanel: React.FC<PipelinesPanelProps> = () => {
  // ── State ──
  const [pipelineName, setPipelineName] = useState('');
  const [sourceFiles, setSourceFiles] = useState<string[]>([]);
  const [sourceFilesError, setSourceFilesError] = useState(false);
  const [selectedSource, setSelectedSource] = useState('');
  const [sourcePreview, setSourcePreview] = useState<ETLSourcePreview | null>(null);
  const [transforms, setTransforms] = useState<ETLTransformStep[]>([]);
  const [destFormat, setDestFormat] = useState('csv');
  const [destFilename, setDestFilename] = useState('');
  const [result, setResult] = useState<ETLExecutionResult | null>(null);
  const [isLoading, setIsLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [activeTab, setActiveTab] = useState<'visual' | 'ai' | 'saved'>('ai');
  const [showAddStep, setShowAddStep] = useState(false);

  // ── AI Pipeline State ──
  const [aiPrompt, setAiPrompt] = useState('');
  const [aiGenerating, setAiGenerating] = useState(false);
  const [aiPipeline, setAiPipeline] = useState<PipelineDef | null>(null);
  const [aiRun, setAiRun] = useState<PipelineRunResult | null>(null);
  const [aiExecuting, setAiExecuting] = useState(false);
  const [aiRunId, setAiRunId] = useState<string | null>(null);
  const [aiError, setAiError] = useState<string | null>(null);

  // ── Kafka source override ──
  const [kafkaEnabled, setKafkaEnabled] = useState(false);
  const [kafkaBootstrap, setKafkaBootstrap] = useState('localhost:9092');
  const [kafkaTopic, setKafkaTopic] = useState('');
  const [kafkaGroupId, setKafkaGroupId] = useState('');
  const [kafkaMaxMessages, setKafkaMaxMessages] = useState(1000);
  const [kafkaTimeoutMs, setKafkaTimeoutMs] = useState(5000);
  const [kafkaFromBeginning, setKafkaFromBeginning] = useState(true);

  // ── Saved Pipelines State ──
  const [savedPipelines, setSavedPipelines] = useState<PipelineListItem[]>([]);
  const [savedLoading, setSavedLoading] = useState(false);
  const [savedError, setSavedError] = useState<string | null>(null);
  const [deletingId, setDeletingId] = useState<string | null>(null);

  // ── Toast Notifications — shared queue owned by Workbench.tsx (BUG-148) ──
  const toastCtx = useToast();
  const showToast = (message: string, type: 'success' | 'error' = 'success') => {
    if (type === 'success') toastCtx.success(message);
    else toastCtx.error(message);
  };

  // ── Fetch available uploaded files ──
  useEffect(() => {
    fetchSourceFiles();
  }, []);

  // ── Fetch saved pipelines when tab changes ──
  useEffect(() => {
    if (activeTab === 'saved') {
      fetchSavedPipelines();
    }
  }, [activeTab]);

  const fetchSavedPipelines = async () => {
    setSavedLoading(true);
    setSavedError(null);
    try {
      const resp = await pipelineService.list();
      if (resp.status === 'success') {
        setSavedPipelines(resp.pipelines);
      } else {
        setSavedError('Failed to load saved pipelines');
      }
    } catch (e: any) {
      setSavedError(e.message || 'Failed to load saved pipelines');
    } finally {
      setSavedLoading(false);
    }
  };

  const handleLoadPipeline = async (pipelineId: string) => {
    try {
      const resp = await pipelineService.get(pipelineId);
      if (resp.status === 'success' && resp.pipeline) {
        setAiPipeline(resp.pipeline);
        setAiRun(null);
        setAiError(null);
        setAiPrompt(resp.pipeline.generated_from_prompt || resp.pipeline.description || '');
        setActiveTab('ai');
        showToast(`Loaded pipeline: ${resp.pipeline.name}`);
      }
    } catch (e: any) {
      showToast(e.message || 'Failed to load pipeline', 'error');
    }
  };

  const handleDeletePipeline = async (pipelineId: string, name: string) => {
    if (!confirm(`Delete pipeline "${name}"? This cannot be undone.`)) return;
    setDeletingId(pipelineId);
    try {
      await pipelineService.remove(pipelineId);
      setSavedPipelines(prev => prev.filter(p => p.id !== pipelineId));
      showToast(`Deleted pipeline: ${name}`);
    } catch (e: any) {
      showToast(e.message || 'Failed to delete pipeline', 'error');
    } finally {
      setDeletingId(null);
    }
  };

  const handleUseTemplate = (template: PipelineTemplate) => {
    setAiPrompt(template.prompt);
    setAiPipeline(null);
    setAiRun(null);
    setAiError(null);
    setActiveTab('ai');
    showToast(`Template loaded: ${template.name}`);
  };

  const fetchSourceFiles = async () => {
    // BUG-251: this was a bare fetch with no Authorization header, so the gateway
    // never listed the signed-in user's uploads and the dropdown stayed empty.
    try {
      const DATA_EXTENSIONS = ['.csv', '.json', '.parquet'];
      const files = await uploadService.getUploadedFiles();
      setSourceFilesError(false);
      setSourceFiles(
        files
          .map(f => f.filename)
          .filter(n => n && DATA_EXTENSIONS.some(ext => n.toLowerCase().endsWith(ext))),
      );
    } catch {
      setSourceFiles([]);
      setSourceFilesError(true);
    }
  };

  // ── Load source preview ──
  // BUG-395: a slower preview for a previously selected file must not overwrite the
  // preview (and column list) of the file selected now -- only the latest request lands.
  const previewSeq = useRef(0);
  const loadSourcePreview = useCallback(async (filename: string) => {
    if (!filename) return;
    const seq = ++previewSeq.current;
    setIsLoading(true);
    setError(null);
    try {
      const preview = await etlService.previewSource(filename, 10);
      if (seq !== previewSeq.current) return;
      setSourcePreview(preview);
    } catch (e: any) {
      if (seq !== previewSeq.current) return;
      setError(e.message || 'Failed to preview source file');
      setSourcePreview(null);
    } finally {
      if (seq === previewSeq.current) setIsLoading(false);
    }
  }, []);

  const handleSourceChange = (file: string) => {
    setSelectedSource(file);
    setSourcePreview(null); // the steps' forms offer its columns
    setResult(null);
    setTransforms([]);
    if (file) loadSourcePreview(file);
  };

  // ── Transform step management ──
  const addTransform = (type: TransformType) => {
    const newStep: ETLTransformStep = {
      id: `step_${Date.now()}`,
      type,
      description: '',
      config: getDefaultConfig(type),
    };
    setTransforms([...transforms, newStep]);
    setShowAddStep(false);
  };

  const updateTransform = (id: string, updates: Partial<ETLTransformStep>) => {
    setTransforms(transforms.map(t => t.id === id ? { ...t, ...updates } : t));
  };

  const removeTransform = (id: string) => {
    setTransforms(transforms.filter(t => t.id !== id));
  };

  const moveTransform = (index: number, direction: 'up' | 'down') => {
    const newIndex = direction === 'up' ? index - 1 : index + 1;
    if (newIndex < 0 || newIndex >= transforms.length) return;
    const updated = [...transforms];
    [updated[index], updated[newIndex]] = [updated[newIndex], updated[index]];
    setTransforms(updated);
  };

  // ── Execute pipeline ──
  const executePipeline = async (previewOnly: boolean) => {
    if (!selectedSource) {
      setError('Please select a source file first.');
      return;
    }
    setIsLoading(true);
    setError(null);
    setResult(null);

    const payload = {
      name: pipelineName || 'Untitled Pipeline',
      source_file: selectedSource,
      destination_format: destFormat,
      destination_filename: destFilename || undefined,
      transforms,
      preview_only: previewOnly,
    };
    try {
      const res = await etlService.execute(payload);
      if (res.status === 'error') {
        const errMsg = res.error || 'Pipeline execution failed';
        console.error('[ETL] Pipeline error:', errMsg);
        setError(errMsg);
      } else {
        setResult(res);
      }
    } catch (e: any) {
      const errMsg = e.message || 'Pipeline execution failed';
      console.error('[ETL] Pipeline exception:', e);
      setError(errMsg);
    } finally {
      setIsLoading(false);
    }
  };

  // ── Download result ──
  const handleDownload = () => {
    if (!result?.output?.file) return;
    const file = result.output.file;
    fetchProtectedFile(etlService.getDownloadUrl(file), { downloadAs: file })
      .catch((e: Error) => setError(e.message));
  };

  // ── AI Pipeline: Generate ──
  const handleAiGenerate = async () => {
    if (!aiPrompt.trim()) return;
    setAiGenerating(true);
    setAiError(null);
    setAiPipeline(null);
    setAiRun(null);
    try {
      const resp = await pipelineService.generate(aiPrompt.trim(), selectedSource || undefined);
      if (resp.status === 'success' && resp.pipeline) {
        setAiPipeline(resp.pipeline);
      } else {
        setAiError(resp.error || 'Failed to generate pipeline');
      }
    } catch (e: any) {
      setAiError(e.message || 'Failed to generate pipeline');
    } finally {
      setAiGenerating(false);
    }
  };

  // ── AI Pipeline: Execute (live SSE) ──
  const handleAiExecute = async (previewOnly: boolean) => {
    if (!aiPipeline) return;
    setAiExecuting(true);
    setAiError(null);
    setAiRun(null);
    setAiRunId(null);

    // Apply Kafka source override if enabled
    let pipelineToRun = aiPipeline;
    if (kafkaEnabled) {
      if (!kafkaTopic.trim() || !kafkaBootstrap.trim()) {
        setAiError('Kafka source requires bootstrap_servers and topic');
        setAiExecuting(false);
        return;
      }
      pipelineToRun = {
        ...aiPipeline,
        source: {
          type: 'kafka',
          connection: {
            bootstrap_servers: kafkaBootstrap.trim(),
            topic: kafkaTopic.trim(),
            group_id: kafkaGroupId.trim() || undefined,
            max_messages: kafkaMaxMessages,
            timeout_ms: kafkaTimeoutMs,
            from_beginning: kafkaFromBeginning,
            format: 'json',
          },
        },
      };
    }

    try {
      const resp = await pipelineService.executeAsync(pipelineToRun, previewOnly);
      if (resp.status === 'success' && resp.run_id) {
        setAiRunId(resp.run_id);
      } else {
        setAiError('Pipeline execution could not be started');
        setAiExecuting(false);
      }
    } catch (e: any) {
      setAiError(e.message || 'Pipeline execution failed');
      setAiExecuting(false);
    }
  };

  const handleAiRunComplete = useCallback((summary: PipelineRunSummary) => {
    setAiRun(summary as unknown as PipelineRunResult);
  }, []);
  const handleAiRunSettled = useCallback(() => setAiExecuting(false), []);

  // ── AI Pipeline: Save ──
  const handleAiSave = async () => {
    if (!aiPipeline) return;
    try {
      const resp = await pipelineService.save(aiPipeline);
      if (resp.status === 'success') {
        setAiError(null);
        showToast(`Pipeline saved: ${resp.name}`);
        // Refresh saved list in background
        fetchSavedPipelines();
      }
    } catch (e: any) {
      setAiError(e.message || 'Failed to save pipeline');
      showToast(e.message || 'Failed to save pipeline', 'error');
    }
  };

  // ── Visual Builder: Save as Pipeline ──
  const handleVisualSave = async () => {
    if (!selectedSource || transforms.length === 0) {
      setError('Add at least one transform step before saving.');
      return;
    }
    const pipeline: PipelineDef = {
      name: pipelineName || 'Untitled Pipeline',
      description: `Visual pipeline: ${transforms.length} step(s) on ${selectedSource}`,
      source: { type: 'file', file_name: selectedSource },
      steps: transforms.map((t, i) => ({
        id: t.id || `step_${i}`,
        type: t.type,
        description: t.description || `${t.type} step`,
        config: t.config,
        join_source: t.join_source,
      })),
      sink: { type: 'file', format: destFormat, file_name: destFilename || undefined },
      tags: ['visual-builder'],
    };
    try {
      const resp = await pipelineService.save(pipeline);
      if (resp.status === 'success') {
        showToast(`Pipeline saved: ${resp.name}`);
        fetchSavedPipelines();
      }
    } catch (e: any) {
      setError(e.message || 'Failed to save pipeline');
      showToast(e.message || 'Failed to save pipeline', 'error');
    }
  };

  // ── AI Pipeline: Download output ──
  const handleAiDownload = () => {
    if (!aiRun?.output_file) return;
    const file = aiRun.output_file;
    fetchProtectedFile(pipelineService.getDownloadUrl(file), { downloadAs: file })
      .catch((e: Error) => setAiError(e.message));
  };

  // ── AI Pipeline: Edit steps in Visual Builder ──
  const handleEditInVisualBuilder = () => {
    if (!aiPipeline) return;
    // Convert AI pipeline steps → visual builder transforms
    const converted: ETLTransformStep[] = aiPipeline.steps.map((step, i) => ({
      id: step.id || `step_${Date.now()}_${i}`,
      type: step.type as TransformType,
      description: step.description || '',
      config: step.config || {},
      join_source: step.join_source,
    }));
    // Use AI pipeline source file if available, also if it is the selected one: the AI tab
    // selects a file without reading its columns. BUG-426: switch the source first --
    // handleSourceChange clears the transforms, and it used to run after the
    // converted steps were set, discarding them.
    if (aiPipeline.source.file_name) handleSourceChange(aiPipeline.source.file_name);
    setTransforms(converted);
    // Set destination format from sink
    if (aiPipeline.sink.format) {
      setDestFormat(aiPipeline.sink.format);
    }
    setPipelineName(aiPipeline.name || '');
    setActiveTab('visual');
  };

  /* ==============================================================
     RENDER
     ============================================================== */
  return (
    <div className="flex h-full min-h-0 flex-col gap-4">
      {/* ── Header ── */}
      <div className="flex flex-wrap items-center justify-between gap-3 rounded-none border border-border bg-card px-4 py-3">
        <div className="flex items-center gap-3">
          <span className="flex size-8 shrink-0 items-center justify-center rounded-none border border-primary/40 bg-primary/10 text-primary">
            <Settings className="size-4" />
          </span>
          <div>
            <h2 className="font-display text-base font-semibold text-card-foreground">Data Pipeline Builder</h2>
            <p className="mt-0.5 text-xs text-text-tertiary">Build pipelines with AI or the visual step editor</p>
          </div>
        </div>
        <div className="flex gap-1">
          <button
            type="button"
            className={cn(TAB_BASE, activeTab === 'ai' ? TAB_ACTIVE : TAB_INACTIVE)}
            onClick={() => setActiveTab('ai')}
          >
            AI Pipeline
          </button>
          <button
            type="button"
            className={cn(TAB_BASE, activeTab === 'visual' ? TAB_ACTIVE : TAB_INACTIVE)}
            onClick={() => setActiveTab('visual')}
          >
            Visual Builder
          </button>
          <button
            type="button"
            className={cn(TAB_BASE, activeTab === 'saved' ? TAB_ACTIVE : TAB_INACTIVE)}
            onClick={() => setActiveTab('saved')}
          >
            Saved
          </button>
        </div>
      </div>

      {error && activeTab !== 'ai' && (
        <div className={ERROR_BANNER}>
          <span className="flex-1">{error}</span>
          <button aria-label="Dismiss" title="Dismiss" onClick={() => setError(null)} className="opacity-60 hover:opacity-100">
            <span aria-hidden="true">✕</span>
          </button>
        </div>
      )}

      {/* ── KPI Stats Bar ── */}
      {(() => {
        const outputRows = result?.output.row_count ?? aiRun?.rows_written ?? null;
        const lastStatus = result?.status ?? aiRun?.status ?? null;
        const statusClass = resultStatusClass(lastStatus);
        const cards: { label: string; value: string; sub: string; colorClass?: string }[] = [
          { label: 'Source Files', value: String(sourceFiles.length), sub: 'available' },
          { label: 'Pipeline Steps', value: String(transforms.length), sub: 'build steps' },
          { label: 'Output Rows', value: outputRows != null ? outputRows.toLocaleString() : '—', sub: 'last run' },
          { label: 'Last Status', value: lastStatus ? lastStatus.charAt(0).toUpperCase() + lastStatus.slice(1) : '—', sub: 'execution', colorClass: statusClass },
        ];
        return (
          <div className="grid shrink-0 grid-cols-[repeat(auto-fit,minmax(min(140px,100%),1fr))] gap-3">
            {cards.map(({ label, value, sub, colorClass }) => (
              <div key={label} className="rounded-none border border-border bg-card px-5 py-4">
                <div className="font-mono text-2xs font-semibold uppercase tracking-wide text-text-tertiary">{label}</div>
                <div className={cn('mt-1 font-mono text-2xl font-bold leading-none', colorClass || 'text-card-foreground')}>{value}</div>
                <div className="mt-0.5 text-xs text-text-tertiary">{sub}</div>
              </div>
            ))}
          </div>
        );
      })()}

      {/* ═══════════════════════════════════════════════════════════
          AI Pipeline Tab
          ═══════════════════════════════════════════════════════════ */}
      {activeTab === 'ai' && (
        <div className="flex flex-col gap-4">
          {/* Prompt input */}
          <div className="flex flex-col gap-3">
            <div className={SECTION_HEADER}>
              <span className={STEP_BADGE}>1</span>
              <span className={SECTION_TITLE}>Describe Your Pipeline</span>
            </div>
            <textarea
              className={cn(TEXTAREA, 'min-h-[90px]')}
              placeholder="e.g., Read products.csv, filter items with rating above 4, sort by price descending, drop the stock column, and export as CSV"
              value={aiPrompt}
              onChange={e => setAiPrompt(e.target.value)}
              rows={4}
            />
            <div className="flex flex-wrap items-center gap-3">
              {sourceFilesError && (
                <span role="alert" className="font-mono text-2xs text-danger">Could not load your uploaded files</span>
              )}
              {sourceFiles.length > 0 && (
                <select
                  className={cn(SELECT, 'max-w-[260px]')}
                  value={selectedSource}
                  onChange={e => setSelectedSource(e.target.value)}
                  disabled={kafkaEnabled}
                >
                  <option value="">Auto-detect source file</option>
                  {sourceFiles.map(f => <option key={f} value={f}>{f}</option>)}
                </select>
              )}
              <label className="flex items-center gap-1.5 text-sm text-card-foreground">
                <input
                  type="checkbox"
                  checked={kafkaEnabled}
                  onChange={e => setKafkaEnabled(e.target.checked)}
                  className="accent-primary"
                />
                Use Kafka source
              </label>
              <Button type="button" onClick={handleAiGenerate} disabled={aiGenerating || !aiPrompt.trim()}>
                {aiGenerating ? 'Generating…' : 'Generate Pipeline'}
              </Button>
            </div>

            {kafkaEnabled && (
              <div className="mt-1 grid grid-cols-[repeat(auto-fit,minmax(min(180px,100%),1fr))] gap-2.5 rounded-none border border-border p-3">
                <label className="flex flex-col gap-1 text-xs text-text-secondary">
                  Bootstrap servers
                  <input
                    className={INPUT}
                    value={kafkaBootstrap}
                    onChange={e => setKafkaBootstrap(e.target.value)}
                    placeholder="localhost:9092"
                  />
                </label>
                <label className="flex flex-col gap-1 text-xs text-text-secondary">
                  Topic
                  <input
                    className={INPUT}
                    value={kafkaTopic}
                    onChange={e => setKafkaTopic(e.target.value)}
                    placeholder="events"
                  />
                </label>
                <label className="flex flex-col gap-1 text-xs text-text-secondary">
                  Group ID (optional)
                  <input
                    className={INPUT}
                    value={kafkaGroupId}
                    onChange={e => setKafkaGroupId(e.target.value)}
                    placeholder="aura-pipeline"
                  />
                </label>
                <label className="flex flex-col gap-1 text-xs text-text-secondary">
                  Max messages
                  <input
                    className={INPUT}
                    type="number"
                    min={1}
                    value={kafkaMaxMessages}
                    onChange={e => setKafkaMaxMessages(parseInt(e.target.value, 10) || 1000)}
                  />
                </label>
                <label className="flex flex-col gap-1 text-xs text-text-secondary">
                  Idle timeout (ms)
                  <input
                    className={INPUT}
                    type="number"
                    min={500}
                    step={500}
                    value={kafkaTimeoutMs}
                    onChange={e => setKafkaTimeoutMs(parseInt(e.target.value, 10) || 5000)}
                  />
                </label>
                <label className="flex items-center gap-1.5 text-xs text-text-secondary">
                  <input
                    type="checkbox"
                    checked={kafkaFromBeginning}
                    onChange={e => setKafkaFromBeginning(e.target.checked)}
                    className="accent-primary"
                  />
                  Read from beginning
                </label>
              </div>
            )}
          </div>

          {aiError && (
            <div className={ERROR_BANNER}>
              <span className="flex-1">{aiError}</span>
              <button aria-label="Dismiss" title="Dismiss" onClick={() => setAiError(null)} className="opacity-60 hover:opacity-100">
                <span aria-hidden="true">✕</span>
              </button>
            </div>
          )}

          {/* Generated pipeline definition */}
          {aiPipeline && (
            <>
              <div className="flex flex-col gap-3">
                <div className={SECTION_HEADER}>
                  <span className={STEP_BADGE}>2</span>
                  <span className={SECTION_TITLE}>Generated Pipeline: {aiPipeline.name}</span>
                  {aiPipeline.tags?.includes('llm-free') && (
                    <span
                      className="rounded-none border border-warn/40 bg-warn/10 px-1.5 py-0.5 font-mono text-2xs font-bold text-warn"
                      title="Generated locally without LLM — no API calls, no rate limits"
                    >
                      Local
                    </span>
                  )}
                </div>
                {aiPipeline.description && (
                  <p className="text-sm text-text-tertiary">{aiPipeline.description}</p>
                )}

                {/* Source → Steps → Sink visual */}
                <div className="flex flex-wrap items-center gap-2 rounded-none border border-border bg-secondary p-4">
                  <div className="flex min-w-[90px] flex-col gap-1 rounded-none border border-info/40 bg-info/10 px-3 py-2.5">
                    <span className="font-mono text-2xs font-bold uppercase tracking-wide text-text-tertiary">Source</span>
                    <span className="break-all font-mono text-2xs text-text-secondary">
                      {aiPipeline.source.type === 'file'
                        ? aiPipeline.source.file_name || 'file'
                        : `${aiPipeline.source.type}://${aiPipeline.source.table || 'query'}`}
                    </span>
                  </div>

                  {aiPipeline.steps.map((step, i) => (
                    <React.Fragment key={step.id || i}>
                      <span className="flex shrink-0 items-center self-center text-lg text-text-tertiary">→</span>
                      <div className="flex min-w-[90px] flex-col gap-1 rounded-none border border-border bg-card px-3 py-2.5">
                        <span className="font-mono text-2xs font-bold uppercase tracking-wide text-text-tertiary">
                          {step.type.replace(/_/g, ' ')}
                        </span>
                        <span className="break-all font-mono text-2xs text-text-secondary">{step.description}</span>
                      </div>
                    </React.Fragment>
                  ))}

                  <span className="flex shrink-0 items-center self-center text-lg text-text-tertiary">→</span>
                  <div className="flex min-w-[90px] flex-col gap-1 rounded-none border border-primary/40 bg-primary/10 px-3 py-2.5">
                    <span className="font-mono text-2xs font-bold uppercase tracking-wide text-text-tertiary">Sink</span>
                    <span className="break-all font-mono text-2xs text-primary">
                      {aiPipeline.sink.type === 'file'
                        ? aiPipeline.sink.format || 'csv'
                        : aiPipeline.sink.type === 'preview'
                          ? 'Preview'
                          : aiPipeline.sink.type}
                    </span>
                  </div>
                </div>

                {/* Step detail cards */}
                <div className="flex flex-col gap-2">
                  {aiPipeline.steps.map((step, i) => (
                    <div key={step.id || i} className="flex items-start gap-3 rounded-none border border-border bg-card px-3 py-2.5">
                      <span className={STEP_BADGE}>{i + 1}</span>
                      <div>
                        <strong className="text-sm font-semibold text-card-foreground">{step.type.replace(/_/g, ' ')}</strong>
                        {step.description && <span className="text-xs text-text-tertiary"> — {step.description}</span>}
                        <div className="mt-1 flex flex-wrap gap-1.5">
                          {Object.entries(step.config).map(([k, v]) => (
                            <span key={k} className={CHIP}>
                              {k}: {typeof v === 'object' ? JSON.stringify(v) : String(v)}
                            </span>
                          ))}
                        </div>
                      </div>
                    </div>
                  ))}
                </div>
              </div>

              {/* Execute buttons */}
              <div className="flex flex-wrap items-center gap-2">
                <Button type="button" variant="outline" size="sm" onClick={() => handleAiExecute(true)} disabled={aiExecuting}>
                  {aiExecuting ? 'Loading…' : 'Preview'}
                </Button>
                <Button type="button" size="lg" onClick={() => handleAiExecute(false)} disabled={aiExecuting}>
                  {aiExecuting ? 'Running…' : 'Execute Pipeline'}
                </Button>
                <Button type="button" variant="ghost" size="sm" onClick={handleAiSave}>
                  Save Pipeline
                </Button>
                {aiPipeline.source.type === 'file' && (
                  <Button type="button" variant="ghost" size="sm" onClick={handleEditInVisualBuilder}>
                    Edit in Visual Builder
                  </Button>
                )}
              </div>
            </>
          )}

          {/* ── Live pipeline run (SSE) ── */}
          {aiRunId && (
            <div className="mt-4">
              <PipelineMonitor runId={aiRunId} onComplete={handleAiRunComplete} onSettled={handleAiRunSettled} />
            </div>
          )}

          {/* ── AI Run Result ── */}
          {aiRun && (
            <PipelineResultCard
              title={runTitle(aiRun.status)}
              error={aiRun.error}
              heal={aiRun.heal}
              sourceRows={aiRun.rows_read}
              outputRows={aiRun.rows_written}
              statsLabel={`${aiRun.steps_executed} steps · ${aiRun.duration_ms.toFixed(0)}ms`}
              columns={aiRun.columns_out.map(name => ({ name }))}
              sql={aiRun.sql_generated}
              previewData={aiRun.preview_data ?? []}
              downloadFile={aiRun.output_file}
              onDownload={handleAiDownload}
            />
          )}
        </div>
      )}

      {/* ═══════════════════════════════════════════════════════════
          Visual / Natural Language Tabs (existing ETL)
          ═══════════════════════════════════════════════════════════ */}
      {activeTab !== 'ai' && activeTab !== 'saved' && (
        <div className="flex flex-col gap-4">

      {/* ── Pipeline Name ── */}
      <div className="flex flex-col gap-3">
        <label className={FORM_LABEL}>Pipeline Name</label>
        <input
          className={INPUT}
          placeholder="e.g., Clean Products Data"
          value={pipelineName}
          onChange={e => setPipelineName(e.target.value)}
        />
      </div>

      {/* ── STEP 1: Source ── */}
      <div className="flex flex-col gap-3">
        <div className={SECTION_HEADER}>
          <span className={STEP_BADGE}>1</span>
          <span className={SECTION_TITLE}>Extract — Source File</span>
        </div>
        <div className="flex items-center gap-2">
          <select
            className={SELECT}
            value={selectedSource}
            onChange={e => handleSourceChange(e.target.value)}
          >
            <option value="">Select an uploaded file…</option>
            {sourceFiles.map(f => (
              <option key={f} value={f}>{f}</option>
            ))}
          </select>
          <Button type="button" variant="outline" size="icon" onClick={fetchSourceFiles} title="Refresh file list">
            <RefreshCw className="size-3.5" />
          </Button>
          {sourceFilesError && (
            <span role="alert" className="font-mono text-2xs text-danger">Could not load your uploaded files</span>
          )}
        </div>

        {isLoading && !result && !sourcePreview && (
          <EmptyState intent="awaiting" title="Loading source preview" />
        )}

        {sourcePreview && (
          <div className="flex flex-col gap-3">
            <div className="flex flex-wrap gap-4">
              <span className={STAT}>
                <strong className="font-mono font-bold text-card-foreground">{sourcePreview.row_count.toLocaleString()}</strong> rows
              </span>
              <span className={STAT}>
                <strong className="font-mono font-bold text-card-foreground">{sourcePreview.columns.length}</strong> columns
              </span>
              <span className={STAT_MUTED}>
                table: <code className="font-mono">{sourcePreview.table_name}</code>
              </span>
            </div>
            <div className="flex flex-wrap gap-1.5">
              {sourcePreview.columns.map(col => (
                <span key={col.name} className={CHIP} title={col.type}>
                  {col.name} <span className="text-text-tertiary">{col.type}</span>
                </span>
              ))}
            </div>
            {sourcePreview.preview.length > 0 && (
              <details className="mt-2">
                <summary className="cursor-pointer py-1.5 text-xs text-text-tertiary hover:text-text-secondary">
                  Preview first {sourcePreview.preview.length} rows
                </summary>
                <div className={TABLE_WRAP}>
                  <table className={TABLE}>
                    <thead>
                      <tr>
                        {sourcePreview.columns.map(c => <th key={c.name} className={TH}>{c.name}</th>)}
                      </tr>
                    </thead>
                    <tbody>
                      {sourcePreview.preview.map((row, i) => (
                        <tr key={i}>
                          {sourcePreview.columns.map(c => (
                            <td key={c.name} className={TD}>{String(row[c.name] ?? '')}</td>
                          ))}
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </details>
            )}
          </div>
        )}
      </div>

      {/* ── STEP 2: Transform ── */}
      <div className="flex flex-col gap-3">
        <div className={SECTION_HEADER}>
          <span className={STEP_BADGE}>2</span>
          <span className={SECTION_TITLE}>Transform — Processing Steps</span>
          <span className={STEP_COUNT}>{transforms.length} step{transforms.length !== 1 ? 's' : ''}</span>
        </div>

        {/* Transform steps list */}
        <div className="flex flex-col gap-2">
          {transforms.length === 0 ? (
            <div className="rounded-none border border-dashed border-border">
              <EmptyState
                intent="empty"
                title="No transform steps yet"
                description={'Click "Add Step" below, or use the AI Pipeline tab to generate steps automatically.'}
              />
            </div>
          ) : (
            transforms.map((step, idx) => (
              <TransformStepCard
                key={step.id}
                step={step}
                index={idx}
                columns={columnsBefore(sourcePreview?.columns || [], transforms.slice(0, idx))}
                total={transforms.length}
                onUpdate={(updates) => updateTransform(step.id, updates)}
                onRemove={() => removeTransform(step.id)}
                onMove={(dir) => moveTransform(idx, dir)}
              />
            ))
          )}
        </div>

        {/* Add Step grid — always shown in visual builder */}
          <div className="mt-2">
            {showAddStep ? (
              <div className="grid grid-cols-[repeat(auto-fill,minmax(100px,1fr))] gap-2 rounded-none border border-border bg-secondary p-3">
                {TRANSFORM_TYPES.map(t => (
                  <button
                    key={t.value}
                    type="button"
                    className={ADD_STEP_BTN}
                    onClick={() => addTransform(t.value)}
                  >
                    <span className="font-mono text-2xs font-bold text-primary">{t.icon}</span>
                    <span>{t.label}</span>
                  </button>
                ))}
                <button
                  type="button"
                  className="col-span-full flex flex-col items-center gap-1 rounded-none border border-dashed border-border bg-transparent px-2 py-2.5 font-mono text-2xs text-text-tertiary transition-colors hover:border-danger/40 hover:bg-danger/10 hover:text-danger"
                  onClick={() => setShowAddStep(false)}
                >
                  ✕ Cancel
                </button>
              </div>
            ) : (
              <button
                type="button"
                className="w-full rounded-none border border-dashed border-border bg-secondary px-4 py-2 text-center font-mono text-xs text-text-tertiary transition-colors hover:border-primary/40 hover:bg-primary/10 hover:text-primary disabled:cursor-not-allowed disabled:opacity-40"
                onClick={() => setShowAddStep(true)}
                disabled={!selectedSource}
              >
                + Add Transform Step
              </button>
            )}
          </div>
      </div>

      {/* ── STEP 3: Destination ── */}
      <div className="flex flex-col gap-3">
        <div className={SECTION_HEADER}>
          <span className={STEP_BADGE}>3</span>
          <span className={SECTION_TITLE}>Load — Destination</span>
        </div>
        <div className="flex items-center gap-3">
          <div className="flex gap-2">
            {DEST_FORMATS.map(f => (
              <button
                key={f.value}
                type="button"
                className={cn(FORMAT_BASE, destFormat === f.value && FORMAT_ACTIVE)}
                onClick={() => setDestFormat(f.value)}
              >
                <span>{f.icon}</span> {f.label}
              </button>
            ))}
          </div>
          <input
            className={cn(INPUT_SM, 'font-mono')}
            placeholder="Output filename (optional)"
            value={destFilename}
            onChange={e => setDestFilename(e.target.value)}
          />
        </div>
      </div>

      {/* ── Execute ── */}
      <div className="flex flex-wrap items-center gap-2">
        <Button type="button" variant="outline" size="sm" onClick={() => executePipeline(true)} disabled={isLoading || !selectedSource}>
          {isLoading ? 'Loading…' : 'Preview Result'}
        </Button>
        <Button type="button" size="lg" onClick={() => executePipeline(false)} disabled={isLoading || !selectedSource}>
          {isLoading ? 'Running…' : 'Execute Pipeline'}
        </Button>
        <Button type="button" variant="ghost" size="sm" onClick={handleVisualSave} disabled={!selectedSource || transforms.length === 0}>
          Save Pipeline
        </Button>
      </div>

      {/* ── Result ── */}
      {result && (
        <PipelineResultCard
          title={runTitle(result.status, result.preview_only)}
          heal={result.heal}
          sourceRows={result.source.row_count}
          outputRows={result.output.row_count}
          statsLabel={`${result.transforms_applied} transform${result.transforms_applied !== 1 ? 's' : ''} · ${result.execution_time_ms.toFixed(0)}ms`}
          columns={result.output.columns}
          sql={result.transform_sql}
          previewData={result.preview}
          downloadFile={!result.preview_only ? result.output.file : null}
          onDownload={handleDownload}
        />
      )}

        </div>
      )}

      {/* ═══════════════════════════════════════════════════════════
          Saved Pipelines Tab
          ═══════════════════════════════════════════════════════════ */}
      {activeTab === 'saved' && (
        <div className="flex flex-col gap-5">
          {/* Templates Section */}
          <div className="flex flex-col gap-3">
            <div className={SECTION_HEADER}>
              <span className={STEP_BADGE}>~</span>
              <span className={SECTION_TITLE}>Quick-Start Templates</span>
              <span className={STEP_COUNT}>{PIPELINE_TEMPLATES.length} templates</span>
            </div>
            <div className="grid grid-cols-[repeat(auto-fill,minmax(200px,1fr))] gap-3">
              {PIPELINE_TEMPLATES.map(t => (
                <button
                  key={t.name}
                  type="button"
                  className={TEMPLATE_CARD}
                  onClick={() => handleUseTemplate(t)}
                >
                  <span className="self-start rounded-none border border-primary/40 bg-primary/10 px-1.5 py-0.5 font-mono text-2xs font-bold text-primary">{t.icon}</span>
                  <span className="text-sm font-semibold text-card-foreground">{t.name}</span>
                  <span className="flex-1 text-xs leading-relaxed text-text-tertiary">{t.description}</span>
                  <div className="mt-auto flex flex-wrap gap-1">
                    {t.tags.map(tag => (
                      <span key={tag} className="rounded-none border border-border bg-card px-1.5 py-0.5 font-mono text-2xs text-text-tertiary">{tag}</span>
                    ))}
                  </div>
                </button>
              ))}
            </div>
          </div>

          {/* Saved Pipelines List */}
          <div className="flex flex-col gap-3">
            <div className={SECTION_HEADER}>
              <span className={STEP_BADGE}>#</span>
              <span className={SECTION_TITLE}>Saved Pipelines</span>
              <span className="font-mono text-2xs text-text-tertiary">{savedPipelines.length} pipeline{savedPipelines.length !== 1 ? 's' : ''}</span>
              <Button
                type="button"
                variant="ghost"
                size="xs"
                className="ml-auto"
                onClick={fetchSavedPipelines}
                disabled={savedLoading}
                title="Refresh"
              >
                {savedLoading ? '…' : 'Refresh'}
              </Button>
            </div>

            {savedError && (
              <div className={ERROR_BANNER}>
                <span className="flex-1">⚠️ {savedError}</span>
                <button aria-label="Dismiss" title="Dismiss" onClick={() => setSavedError(null)} className="opacity-60 hover:opacity-100">
                  <span aria-hidden="true">✕</span>
                </button>
              </div>
            )}

            {savedLoading && savedPipelines.length === 0 && (
              <EmptyState intent="awaiting" title="Loading saved pipelines" />
            )}

            {!savedLoading && savedPipelines.length === 0 && !savedError && (
              <EmptyState
                intent="empty"
                title="No saved pipelines yet"
                description={'Generate a pipeline with AI or build one manually, then click "Save Pipeline" to store it here.'}
                action={<Button type="button" onClick={() => setActiveTab('ai')}>Create with AI</Button>}
              />
            )}

            {savedPipelines.length > 0 && (
              <div className="flex flex-col gap-3">
                {savedPipelines.map(p => (
                  <div key={p.id} className="rounded-none border border-border bg-secondary">
                    <div className="flex items-start justify-between gap-3 border-b border-border px-4 py-3">
                      <div>
                        <h4 className="text-sm font-semibold text-card-foreground">{p.name}</h4>
                        {p.description && (
                          <p className="mt-0.5 text-xs text-text-tertiary">{p.description}</p>
                        )}
                      </div>
                      <span className={cn('shrink-0 whitespace-nowrap rounded-none border px-1.5 py-0.5 font-mono text-2xs font-bold', savedStatusClass(p.status))}>
                        {p.status}
                      </span>
                    </div>
                    <div className="flex flex-wrap items-center gap-3 border-b border-border bg-card px-4 py-2 text-xs text-text-tertiary">
                      <span className="flex items-center gap-1">{p.source}</span>
                      <span className="flex items-center gap-1">{p.steps} step{p.steps !== 1 ? 's' : ''}</span>
                      <span className="flex items-center gap-1">{p.sink}</span>
                      {p.created_at && (
                        <span className="ml-auto text-text-tertiary/70">
                          {new Date(p.created_at).toLocaleDateString()}
                        </span>
                      )}
                    </div>
                    {p.tags.length > 0 && (
                      <div className="flex flex-wrap gap-1.5 px-4 py-2">
                        {p.tags.map(tag => (
                          <span key={tag} className="rounded-none border border-border bg-card px-1.5 py-0.5 font-mono text-2xs text-text-tertiary">{tag}</span>
                        ))}
                      </div>
                    )}
                    <div className="flex gap-2 px-4 py-3">
                      <Button type="button" size="sm" onClick={() => handleLoadPipeline(p.id)}>
                        Load & Run
                      </Button>
                      <Button
                        type="button"
                        variant="destructive"
                        size="sm"
                        onClick={() => handleDeletePipeline(p.id, p.name)}
                        disabled={deletingId === p.id}
                      >
                        {deletingId === p.id ? 'Deleting…' : 'Delete'}
                      </Button>
                    </div>
                  </div>
                ))}
              </div>
            )}
          </div>
        </div>
      )}
    </div>
  );
};

/* ================================================================
   PipelineResultCard — shared result card for both the AI-pipeline
   run and the visual-builder run (BUG-029 item 5: these two result
   blocks were near-identical ~70-line JSX structures).
   ================================================================ */

type ApprovableProposal = HealProposal & { proposal_id: string };

// Only a pending proposal is approved from this notice: a decided one needs no button. One whose
// approval ended is pending again as soon as a batch needs the repair.
function isApprovable(p: HealProposal): p is ApprovableProposal {
  return p.status === 'pending' && !!p.proposal_id;
}

/** Why the person is asked again about a repair somebody approved before. */
const APPROVAL_ENDED = {
  lapsed: 'An earlier approval lapsed.',
  new_baseline: 'An earlier approval was for a baseline that has since been replaced.',
};

/** The proposals a person can still approve, once each: every source that raised a
 *  proposal reports it, so the same id comes back from several sources. */
function pendingProposals(heal: PipelineHealSummary): ApprovableProposal[] {
  const byId = new Map<string, ApprovableProposal>();
  // The summary reaches the panel from an SSE payload that is cast, not parsed.
  for (const source of heal.sources ?? []) {
    for (const p of source.proposed_repairs ?? []) {
      if (isApprovable(p) && !byId.has(p.proposal_id)) byId.set(p.proposal_id, p);
    }
  }
  return [...byId.values()];
}

/** The repairs a person turned down or took their approval back from, once each: why rows stay held. */
function declinedProposals(heal: PipelineHealSummary): HealProposal[] {
  const declined = (heal.sources ?? []).flatMap(s => s.proposed_repairs ?? [])
    .filter(p => p.status === 'rejected' || p.status === 'revoked');
  return [...new Map(declined.map(p => [p.proposal_id, p])).values()];
}

function approveFailureMessage(e: unknown): string {
  const status = (e as { status?: number } | null)?.status;
  if (status === 409) return 'Somebody already decided on this repair, or its source got a new baseline. Run the pipeline again to see where it stands.';
  // 503: UASR saved the approval and its audit ledger is away, so it takes effect by itself later, or UASR did not
  // answer, and nobody knows. The next run tells either way.
  if (status === 503) return 'The approval could not be confirmed yet. Run the pipeline again in a minute, and approve the repair again if it is still proposed.';
  return 'Could not approve the repair. Try again.';
}

/** An approval that was recorded and that a new baseline ended while it was being made. */
const NOT_IN_FORCE = 'The approval is not in force: the source got a new baseline in the meantime. Run the pipeline again to see where it stands.';

const HealProposalRow: React.FC<{ proposal: ApprovableProposal }> = ({ proposal }) => {
  // An approval lets UASR rewrite this column on every later batch, and it is ledger-logged, so
  // as for a recovery (BUG-143) the first click only arms it and a second, explicit click commits.
  const [phase, setPhase] = useState<'idle' | 'armed' | 'approving' | 'approved'>('idle');
  const [failure, setFailure] = useState<string | null>(null);
  const [ended, setEnded] = useState(false);
  const factor = proposal.proof?.factor;
  const id = proposal.proposal_id;
  const vouch = proposal.type === 'rescale'
    ? UNIT_VOUCH
    : `Confirm that this repair is right for this feed. The approval lasts ${APPROVAL_DAYS} days.`;

  const arm = () => {
    setFailure(null);
    setEnded(false);
    setPhase('armed');
  };
  const approve = async () => {
    setPhase('approving');
    try {
      const { status } = await pipelineService.approveRepairProposal(id, APPROVAL_DAYS);
      if (status !== 'approved') setFailure(NOT_IN_FORCE);
      setPhase(status === 'approved' ? 'approved' : 'idle');
    } catch (e) {
      setFailure(approveFailureMessage(e));
      setPhase('idle');
    }
  };

  return (
    <div className="flex flex-col gap-1">
      <div className="flex flex-wrap items-center gap-2">
        <span>
          {proposal.type === 'rescale' ? (
            <>Column <code className="font-mono">{proposal.column}</code> changed units{typeof factor === 'number' ? ` by a factor of ${factor}` : ''}: restoring it is proposed, not applied.</>
          ) : (
            <>A {proposal.type} repair for column <code className="font-mono">{proposal.column}</code> is proposed, not applied.</>
          )}
          {proposal.approval_ended ? ` ${APPROVAL_ENDED[proposal.approval_ended]}` : null}
          {proposal.warning ? ` ${proposal.warning}` : null}
        </span>
        {phase === 'idle' && (
          <Button
            type="button"
            variant="outline"
            size="xs"
            className="text-card-foreground"
            data-testid={`approve-proposal-${id}`}
            aria-label={`Approve the repair for column ${proposal.column}`}
            onClick={arm}
          >
            Approve
          </Button>
        )}
        {phase === 'approved' && (
          <>
            <span className="font-semibold text-signal">{`Approved for ${APPROVAL_DAYS} days. Later runs apply it when their data still proves it.`}</span>
            <EndApproval proposalId={id} column={proposal.column} onEnded={() => { setEnded(true); setPhase('idle'); }} />
          </>
        )}
        {ended && <span>The approval has ended.</span>}
      </div>
      {(phase === 'armed' || phase === 'approving') && (
        <div
          role="group"
          aria-label={`Confirm approval of the repair for column ${proposal.column}`}
          className="flex flex-wrap items-center gap-2"
        >
          <span>{vouch}</span>
          <Button
            type="button"
            size="xs"
            autoFocus
            data-testid={`confirm-approve-proposal-${id}`}
            onClick={approve}
            disabled={phase === 'approving'}
          >
            {phase === 'approving' ? 'Approving…' : 'Confirm approve'}
          </Button>
          <Button
            type="button"
            variant="ghost"
            size="xs"
            className="text-card-foreground"
            data-testid={`cancel-approve-proposal-${id}`}
            onClick={() => setPhase('idle')}
            disabled={phase === 'approving'}
          >
            Cancel
          </Button>
        </div>
      )}
      {failure && <span role="alert" className="text-danger">{failure}</span>}
    </div>
  );
};

/** What AURA changed in a run's data, and on whose word. */
const RepairsMade: React.FC<{ heal: PipelineHealSummary }> = ({ heal }) => {
  const [ended, setEnded] = useState<string[]>([]);
  const made = (heal.sources ?? []).flatMap(({ source, repairs = [] }) => repairs.map(repair => ({ source, repair })));
  if (made.length === 0) return null;
  return (
    <div data-testid="repairs-made" className="m-4 flex flex-col gap-1 rounded-none border border-border bg-secondary px-3 py-2 text-xs text-text-secondary">
      <span className="font-semibold text-card-foreground">What AURA did with this load before the steps ran:</span>
      {made.map(({ source, repair }) => {
        const approval = repair.proof?.approval;
        return (
          <div key={`${source}:${repair.type}:${repair.column}`} className="flex flex-wrap items-center gap-2">
            <span className="wrap-anywhere">
              {heal.sources.length > 1 ? `${source}: ` : ''}{repairMade(repair)}
              {approval ? ` ${approval.decided_by} approved this until ${localDay(approval.expires_at ?? '')}.` : ''}
            </span>
            {approval && (ended.includes(approval.proposal_id)
              ? <span>The approval has ended.</span>
              : <EndApproval proposalId={approval.proposal_id} column={repair.column} onEnded={() => setEnded(ids => [...ids, approval.proposal_id])} />)}
          </div>
        );
      })}
    </div>
  );
};

const HealNotice: React.FC<{ heal: PipelineHealSummary }> = ({ heal }) => {
  const proposals = pendingProposals(heal);
  // `heal.proposals` also counts a proposal that arrived without an id to approve it by: it still
  // needs a person, so say so.
  const unlisted = Math.max(0, (heal.proposals ?? 0) - proposals.length);
  const alerts = [...new Set((heal.sources ?? []).flatMap(s => s.alerts ?? []).map(a => a.details).filter(Boolean))];
  return (
    <div role="status" data-testid="heal-notice" className="m-4 flex flex-col gap-1 rounded-none border border-warn/40 bg-warn/10 px-3 py-2 text-xs text-warn">
      {heal.rows_quarantined > 0 && (
        <span>
          {heal.rows_quarantined.toLocaleString()} row{heal.rows_quarantined !== 1 ? 's' : ''} could not be verified
          and {heal.rows_quarantined !== 1 ? 'were' : 'was'} held in quarantine, not written to the output
          {heal.quarantine_table ? <> (table <code className="font-mono">{heal.quarantine_table}</code>)</> : null}.
        </span>
      )}
      {heal.alerts > 0 && (
        <span>
          {heal.alerts} data-quality alert{heal.alerts !== 1 ? 's' : ''} raised on this load; the output was written
          and should be reviewed.
        </span>
      )}
      {alerts.map(details => <span key={details} className="wrap-anywhere">{details}</span>)}
      {proposals.map(p => <HealProposalRow key={p.proposal_id} proposal={p} />)}
      {declinedProposals(heal).map(p => (
        <span key={p.proposal_id} className="wrap-anywhere">
          {p.decided_by ?? 'Somebody'} {p.status === 'rejected' ? 'rejected the' : 'ended the approval of the'} repair for column{' '}
          <code className="font-mono">{p.column}</code>, so rows that need it stay held. It can still be approved in the Healing Queue.
        </span>
      ))}
      {unlisted > 0 && (
        <span>
          {unlisted} repair{unlisted !== 1 ? 's are' : ' is'} proposed, not applied, and {unlisted !== 1 ? 'need' : 'needs'} a person's decision.
        </span>
      )}
      {proposals.length + unlisted > 1 && (
        <span>A source's rows stay held until every repair proposed for it is approved.</span>
      )}
    </div>
  );
};

interface PipelineResultColumn {
  name: string;
  type?: string;
}

interface PipelineResultCardProps {
  title: string;
  error?: string;
  heal?: PipelineHealSummary | null;
  sourceRows: number;
  outputRows: number;
  statsLabel: React.ReactNode;
  columns: PipelineResultColumn[];
  sql?: string;
  previewData: Array<Record<string, any>>;
  downloadFile?: string | null;
  onDownload: () => void;
}

const PipelineResultCard: React.FC<PipelineResultCardProps> = ({
  title,
  error,
  heal,
  sourceRows,
  outputRows,
  statsLabel,
  columns,
  sql,
  previewData,
  downloadFile,
  onDownload,
}) => (
  <div className={RESULT_WRAP}>
    <div className={RESULT_HEADER}>
      <h3 className="text-sm font-semibold text-card-foreground">{title}</h3>
      <div className="flex flex-wrap items-center gap-3">
        <span className={STAT}>
          Source: <strong className="font-mono font-bold text-card-foreground">{sourceRows.toLocaleString()}</strong> rows
        </span>
        <span className="text-text-tertiary">→</span>
        <span className={STAT}>
          Output: <strong className="font-mono font-bold text-card-foreground">{outputRows.toLocaleString()}</strong> rows
        </span>
        <span className={STAT_MUTED}>{statsLabel}</span>
      </div>
    </div>

    {error && (
      <div className={cn(ERROR_BANNER, 'm-4')}>{error}</div>
    )}

    {heal && (heal.rows_quarantined > 0 || heal.alerts > 0 || (heal.proposals ?? 0) > 0) && <HealNotice heal={heal} />}
    {heal && <RepairsMade heal={heal} />}

    {/* Output columns */}
    {columns.length > 0 && (
      <div className="flex flex-wrap gap-1.5 px-4 py-2.5">
        {columns.map(col => (
          <span key={col.name} className={CHIP_OUTPUT} title={col.type}>
            {col.name}
            {col.type && (
              <>
                {' '}
                <span className="text-primary/70">{col.type}</span>
              </>
            )}
          </span>
        ))}
      </div>
    )}

    {/* SQL Used */}
    {sql && (
      <details className="px-4 pb-3">
        <summary className="cursor-pointer py-1 text-xs text-text-tertiary hover:text-text-secondary">Generated SQL</summary>
        <pre className="mt-2 overflow-x-auto whitespace-pre rounded-none border border-border bg-card p-3 font-mono text-xs leading-relaxed text-info">{sql}</pre>
      </details>
    )}

    {/* Preview Table */}
    {previewData.length > 0 && (
      <div className={cn(TABLE_WRAP, 'mx-4 mb-3')}>
        <table className={TABLE}>
          <thead>
            <tr>
              {columns.map(c => <th key={c.name} className={TH_RESULT}>{c.name}</th>)}
            </tr>
          </thead>
          <tbody>
            {previewData.map((row, i) => (
              <tr key={i}>
                {columns.map(c => (
                  <td key={c.name} className={TD}>{String(row[c.name] ?? '')}</td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    )}

    {/* Download button */}
    {downloadFile && (
      <div className="px-4 pb-4">
        <Button type="button" onClick={onDownload}>
          Download {downloadFile}
        </Button>
      </div>
    )}
  </div>
);

/* ================================================================
   TransformStepCard — config card for one transform step
   ================================================================ */

type Option = readonly [value: string, text: string];

const FILTER_OPERATORS: Option[] = [
  ['=', 'equals'], ['!=', 'is not'], ['>', 'is more than'], ['>=', 'is at least'], ['<', 'is less than'], ['<=', 'is at most'],
  ['IN', 'is one of'], ['NOT IN', 'is none of'], ['LIKE', 'is like (% stands for any text)'], ['NOT LIKE', 'is not like'],
  ['IS NULL', 'is empty'], ['IS NOT NULL', 'is not empty'],
];
const CALCULATIONS: Option[] = [['SUM', 'Sum'], ['AVG', 'Average'], ['COUNT', 'Count'], ['MIN', 'Smallest'], ['MAX', 'Largest'], ['MEDIAN', 'Median']];
const CAST_TYPES: Option[] = ['VARCHAR', 'INTEGER', 'BIGINT', 'DOUBLE', 'FLOAT', 'BOOLEAN', 'DATE', 'TIMESTAMP'].map(t => [t, t]);

interface Calculation {
  function: string;
  column?: string;
  alias?: string;
}

// A step may come from the AI, whose lists are not always lists.
const listOf = (value: unknown): string[] => (Array.isArray(value) ? value.map(String) : value ? [String(value)] : []);
const calculationsOf = (value: unknown): Calculation[] =>
  Array.isArray(value) ? value.map(c => ({ ...c, function: String(c?.function ?? '').toUpperCase() })) : [];

// The engine tells names apart as SQL does: "Price" and "price" are one column.
const sameName = (a: string, b: string) => a.toLowerCase() === b.toLowerCase();
const hasName = (names: string[], name: string) => names.some(n => sameName(n, name));

/** The name the engine gives a calculation that has none. */
const calculationName = ({ function: fn, column, alias }: Calculation) =>
  alias || `${fn}_${column || '*'}`.replace(/[^A-Za-z0-9_]/gu, '_');

/** The columns a step finds: the file's, as the steps before it leave them. Null where only a run can tell. */
function columnsBefore(source: ETLColumnSchema[], steps: ETLTransformStep[]): string[] | null {
  let columns = source.map(c => c.name);
  for (const { type, config } of steps) {
    if (type === 'rename_columns') {
      const renamed = Object.entries<string>(config.mapping ?? {});
      columns = columns.map(c => renamed.find(([from]) => sameName(from, c))?.[1] || c);
    } else if (type === 'drop_columns') columns = columns.filter(c => !hasName(listOf(config.columns), c));
    else if (type === 'add_column' && config.name && !hasName(columns, config.name)) columns = [...columns, config.name];
    else if (type === 'aggregate') columns = [...listOf(config.group_by), ...calculationsOf(config.aggregations).map(calculationName)];
    else if (type === 'window') columns = [...columns, config.alias || 'window_result'];
    else if (['custom_sql', 'join', 'pivot', 'unpivot'].includes(type)) return null;
  }
  return columns.length ? columns : null;
}

interface FieldProps {
  label: string;
  value: string;
  onChange: (value: string) => void;
  className?: string;
}

const TextField: React.FC<FieldProps & { placeholder?: string; type?: string }> = ({ label, value, onChange, className, ...input }) => {
  const id = useId();
  return (
    <div className={cn(CONFIG_FIELD, className)}>
      <label className={FIELD_LABEL} htmlFor={id}>{label}</label>
      {/* The type is what gives it the drop-downs' height and ground (components.css). */}
      <input id={id} type="text" className={INPUT_SM} value={value} onChange={e => onChange(e.target.value)} {...input} />
    </div>
  );
};

/** A value that is no option, as an AI step may bring one, stays visible instead of reading as the first option. */
const SelectField: React.FC<FieldProps & { options: Option[] }> = ({ label, value, onChange, className, options }) => {
  const id = useId();
  return (
    <div className={cn(CONFIG_FIELD, className)}>
      <label className={FIELD_LABEL} htmlFor={id}>{label}</label>
      <select id={id} className={cn(INPUT_SM, 'cursor-pointer')} value={value} onChange={e => onChange(e.target.value)}>
        {!options.some(([v]) => v === value) && <option value={value}>{value || 'Choose…'}</option>}
        {options.map(([v, text]) => <option key={v} value={v}>{text}</option>)}
      </select>
    </div>
  );
};

const NOT_HERE = 'not a column here';

/** One column: chosen where the columns are known, typed where only a run can tell them. */
const ColumnField: React.FC<FieldProps & { columns: string[] | null; all?: Option }> = ({ columns, all, ...field }) => {
  if (!columns) return <TextField {...field} placeholder={all ? `Name, or ${all[0]} for ${all[1]}` : 'Name'} />;
  const options: Option[] = [...(all ? [all] : []), ...columns.map((c): Option => [c, c])];
  const known = !field.value || hasName(options.map(([v]) => v), field.value);
  return <SelectField {...field} options={known ? options : [...options, [field.value, `${field.value} (${NOT_HERE})`]]} />;
};

/** Several columns. */
const ColumnsField: React.FC<{ label: string; value: string[]; columns: string[] | null; onChange: (value: string[]) => void }> = ({
  label, value, columns, onChange,
}) => {
  const id = useId();
  const [typed, setTyped] = useState('');
  if (!columns) {
    const read = (text: string) => text.split(',').map(s => s.trim()).filter(Boolean);
    // "id," on the way to "id, email" stays as typed for as long as it reads as the setting (BUG-714).
    const text = read(typed).join('\n') === value.join('\n') ? typed : value.join(', ');
    return <TextField label={`${label}, separated by commas`} value={text} onChange={t => { setTyped(t); onChange(read(t)); }} />;
  }
  return (
    <div className={CONFIG_FIELD} role="group" aria-labelledby={id}>
      <span id={id} className={FIELD_LABEL}>{label}</span>
      <div className="flex flex-wrap gap-1.5">
        {[...columns, ...value.filter(v => !hasName(columns, v))].map(c => {
          const chosen = hasName(value, c);
          return (
            <button
              key={c}
              type="button"
              aria-pressed={chosen}
              className={cn(COL_TOGGLE_BASE, chosen && COL_TOGGLE_ACTIVE)}
              onClick={() => onChange(chosen ? value.filter(v => !sameName(v, c)) : [...value, c])}
            >
              {c}{!hasName(columns, c) && ` (${NOT_HERE})`}
            </button>
          );
        })}
      </div>
    </div>
  );
};

const RemoveRow: React.FC<{ what: string; onClick: () => void }> = ({ what, onClick }) => (
  <Button type="button" variant="ghost" size="icon-xs" className="mb-1 self-end hover:text-danger" title={`Remove ${what}`} aria-label={`Remove ${what}`} onClick={onClick}>✕</Button>
);

type Rename = [from: string, to: string];

const RenameFields: React.FC<{ mapping: Record<string, string>; columns: string[] | null; onChange: (mapping: Record<string, string>) => void }> = ({
  mapping, columns, onChange,
}) => {
  const read = (rows: Rename[]): Record<string, string> => Object.fromEntries(rows.filter(([from]) => from));
  // The mapping cannot hold a row without a column yet, so the rows are kept as they stand on the screen.
  const [edited, setEdited] = useState<Rename[]>([['', '']]);
  const rows = JSON.stringify(read(edited)) === JSON.stringify(mapping) ? edited : Object.entries(mapping);
  const change = (next: Rename[]) => { setEdited(next); onChange(read(next)); };
  return (
    <>
      {rows.map(([from, to], i) => (
        <div key={i} className={CONFIG_ROW}>
          <ColumnField
            label="Column"
            value={from}
            columns={columns && columns.filter(c => sameName(c, from) || !hasName(Object.keys(mapping), c))}
            onChange={v => change(rows.map((r, j) => (j === i ? [v, to] : r)))}
          />
          <TextField label="New name" value={to} onChange={v => change(rows.map((r, j) => (j === i ? [from, v] : r)))} />
          {rows.length > 1 && <RemoveRow what={`the new name ${to}`.trim()} onClick={() => change(rows.filter((_, j) => j !== i))} />}
        </div>
      ))}
      <Button type="button" variant="ghost" size="xs" className="self-start" onClick={() => change([...rows, ['', '']])}>+ Rename another column</Button>
    </>
  );
};

interface TransformStepCardProps {
  step: ETLTransformStep;
  index: number;
  columns: string[] | null;
  total: number;
  onUpdate: (updates: Partial<ETLTransformStep>) => void;
  onRemove: () => void;
  onMove: (dir: 'up' | 'down') => void;
}

const TransformStepCard: React.FC<TransformStepCardProps> = ({
  step, index, columns, total, onUpdate, onRemove, onMove,
}) => {
  const { type, config } = step;
  const meta = TRANSFORM_TYPES.find(t => t.value === type);
  const title = meta?.label ?? AI_ONLY_STEPS[type] ?? type;
  const set = (changes: Record<string, unknown>) => onUpdate({ config: { ...config, ...changes } });
  const calculations = calculationsOf(config.aggregations);
  const setCalculation = (i: number, changes: Partial<Calculation>) =>
    set({ aggregations: calculations.map((c, j) => (j === i ? { ...c, ...changes } : c)) });

  return (
    <div role="group" aria-label={`Step ${index + 1}: ${title}`} className="rounded-none border border-border bg-secondary">
      <div className="flex items-center gap-2.5 border-b border-border bg-card px-3 py-2">
        <span className="flex size-5 shrink-0 items-center justify-center rounded-none border border-border bg-card font-mono text-2xs font-bold text-text-tertiary">{index + 1}</span>
        {meta && <span className="rounded-none border border-primary/40 bg-primary/10 px-1.5 py-0.5 font-mono text-2xs font-bold text-primary">{meta.icon}</span>}
        <span className="flex-1 text-sm font-medium text-card-foreground">{title}</span>
        <div className="ml-auto flex items-center gap-1">
          <Button type="button" variant="ghost" size="icon-xs" onClick={() => onMove('up')} disabled={index === 0} title="Move up" aria-label="Move up">↑</Button>
          <Button type="button" variant="ghost" size="icon-xs" onClick={() => onMove('down')} disabled={index === total - 1} title="Move down" aria-label="Move down">↓</Button>
          <Button type="button" variant="ghost" size="icon-xs" className="hover:text-danger" onClick={onRemove} title="Remove" aria-label="Remove step">✕</Button>
        </div>
      </div>

      {/* Description */}
      <input
        className={cn(INPUT_SM, 'mx-3 my-2.5 w-[calc(100%-1.5rem)]')}
        placeholder="Step description (optional)"
        aria-label={`Description of step ${index + 1}`}
        value={step.description}
        onChange={e => onUpdate({ description: e.target.value })}
      />

      {/* Type-specific config, under the names the engine reads (pipeline/models.py, STEP_SETTINGS) */}
      <div className="flex flex-col gap-2.5 px-3 pb-3">
        {type === 'filter' && (config.condition || ('condition' in config && !config.column) ? (
          <>
            <TextField
              label="Keep the rows for which this SQL condition is true"
              placeholder="price > 10 AND category IS NOT NULL"
              value={config.condition ?? ''}
              onChange={condition => set({ condition })}
            />
            <Button type="button" variant="ghost" size="xs" className="self-start" onClick={() => onUpdate({ config: getDefaultConfig('filter') })}>Choose a column instead</Button>
          </>
        ) : (
          <>
            <div className={CONFIG_ROW}>
              <ColumnField label="Keep rows where" value={config.column ?? ''} columns={columns} onChange={column => set({ column })} />
              <SelectField label="Comparison" value={String(config.operator ?? '=').toUpperCase()} options={FILTER_OPERATORS} onChange={operator => set({ operator })} />
              {!/NULL$/i.test(config.operator) && (
                <TextField
                  label={/IN$/i.test(config.operator) ? 'Values, separated by commas' : 'Value'}
                  className="flex-1"
                  value={Array.isArray(config.value) ? config.value.join(', ') : String(config.value ?? '')}
                  onChange={value => set({ value })}
                />
              )}
            </div>
            <Button type="button" variant="ghost" size="xs" className="self-start" onClick={() => onUpdate({ config: { condition: '' } })}>Write it in SQL instead</Button>
          </>
        ))}

        {type === 'sort' && (
          <div className={CONFIG_ROW}>
            <ColumnField label="Column" value={config.column ?? ''} columns={columns} onChange={column => set({ column })} />
            <SelectField
              label="Order"
              value={String(config.direction ?? 'ASC').toUpperCase()}
              options={[['ASC', 'Ascending'], ['DESC', 'Descending']]}
              onChange={direction => set({ direction })}
            />
          </div>
        )}

        {type === 'drop_columns' && (
          <ColumnsField label="Columns to drop" value={listOf(config.columns)} columns={columns} onChange={v => set({ columns: v })} />
        )}

        {type === 'rename_columns' && (
          <RenameFields mapping={config.mapping ?? {}} columns={columns} onChange={mapping => set({ mapping })} />
        )}

        {type === 'add_column' && (
          <div className={CONFIG_ROW}>
            <TextField label="Column name" placeholder="total" value={config.name ?? ''} onChange={name => set({ name })} />
            <TextField label="Expression (SQL)" className="flex-1" placeholder="price * quantity" value={config.expression ?? ''} onChange={expression => set({ expression })} />
          </div>
        )}

        {type === 'aggregate' && (
          <>
            <ColumnsField label="One row for each (none chosen: one for the whole table)" value={listOf(config.group_by)} columns={columns} onChange={group_by => set({ group_by })} />
            {calculations.map((c, i) => (
              <div key={i} className={CONFIG_ROW}>
                <SelectField
                  label="Calculate"
                  value={c.function}
                  options={CALCULATIONS}
                  // Only a count can be of rows.
                  onChange={fn => setCalculation(i, { function: fn, column: fn === 'COUNT' ? c.column || '*' : c.column === '*' ? '' : c.column })}
                />
                <ColumnField
                  label="Of"
                  value={c.column || (c.function === 'COUNT' ? '*' : '')}
                  columns={columns}
                  all={c.function === 'COUNT' ? ['*', 'all rows'] : undefined}
                  onChange={column => setCalculation(i, { column })}
                />
                <TextField label="Name of the result" placeholder={calculationName({ ...c, alias: '' })} value={c.alias ?? ''} onChange={alias => setCalculation(i, { alias })} />
                {calculations.length > 1 && <RemoveRow what={`calculation ${i + 1}`} onClick={() => set({ aggregations: calculations.filter((_, j) => j !== i) })} />}
              </div>
            ))}
            <Button type="button" variant="ghost" size="xs" className="self-start" onClick={() => set({ aggregations: [...calculations, NEW_CALCULATION] })}>+ Add a calculation</Button>
          </>
        )}

        {type === 'deduplicate' && (
          <ColumnsField label="Rows are the same if they agree in these columns (none chosen: in all)" value={listOf(config.columns)} columns={columns} onChange={v => set({ columns: v })} />
        )}

        {type === 'cast_type' && (
          <div className={CONFIG_ROW}>
            <ColumnField label="Column" value={config.column ?? ''} columns={columns} onChange={column => set({ column })} />
            <SelectField label="New type" value={String(config.new_type ?? '').toUpperCase()} options={CAST_TYPES} onChange={new_type => set({ new_type })} />
          </div>
        )}

        {type === 'fill_missing' && (
          <div className={CONFIG_ROW}>
            <ColumnField label="Column" value={config.column ?? ''} columns={columns} all={['*', 'all columns']} onChange={column => set({ column })} />
            <SelectField
              label="Fill with"
              value={config.strategy || 'value'}
              options={[['value', 'a value'], ['mean', 'the average (numbers)'], ['median', 'the median (numbers)']]}
              onChange={strategy => set({ strategy })}
            />
            {(config.column === '*' || (config.strategy || 'value') === 'value') && (
              <TextField
                label={(config.strategy || 'value') === 'value' ? 'Value' : 'Value for the other columns'}
                className="flex-1"
                placeholder={config.column === '*' ? 'Goes into every column it fits: 0 into numbers, a word into text' : '0'}
                value={String(config.fill_value ?? '')}
                onChange={fill_value => set({ fill_value })}
              />
            )}
          </div>
        )}

        {type === 'limit' && (
          <TextField label="Number of rows to keep" type="number" className="max-w-40" value={String(config.count ?? '')} onChange={count => set({ count })} />
        )}

        {type === 'custom_sql' && (
          <div className={CONFIG_FIELD}>
            <label className={FIELD_LABEL} htmlFor={`${step.id}-sql`}>Custom SQL ({'{{prev}}'} is the table so far)</label>
            <textarea
              id={`${step.id}-sql`}
              className={TEXTAREA}
              placeholder={'SELECT *, price * 0.9 AS discounted_price FROM {{prev}}'}
              value={config.expression ?? ''}
              onChange={e => set({ expression: e.target.value })}
              rows={4}
            />
          </div>
        )}

        {type in AI_ONLY_STEPS && (
          <>
            <div className="flex flex-wrap gap-1.5">
              {Object.entries({ ...config, ...(step.join_source && { with: step.join_source.file_name ?? step.join_source.table }) }).map(([k, v]) => (
                <span key={k} className={CHIP}>{k}: {typeof v === 'object' ? JSON.stringify(v) : String(v)}</span>
              ))}
            </div>
            <p className={STAT_MUTED}>The AI wrote this step. It runs as it stands; to change it, describe what you want in the AI Pipeline tab.</p>
          </>
        )}
      </div>
    </div>
  );
};

/* ================================================================
   Helpers
   ================================================================ */

const NEW_CALCULATION: Calculation = { function: 'SUM', column: '', alias: '' };

function getDefaultConfig(type: TransformType): Record<string, any> {
  switch (type) {
    case 'filter': return { column: '', operator: '=', value: '' };
    case 'sort': return { column: '', direction: 'ASC' };
    case 'drop_columns': return { columns: [] };
    case 'rename_columns': return { mapping: {} };
    case 'add_column': return { name: '', expression: '' };
    case 'aggregate': return { group_by: [], aggregations: [NEW_CALCULATION] };
    case 'deduplicate': return { columns: [] };
    case 'cast_type': return { column: '', new_type: 'VARCHAR' };
    case 'fill_missing': return { column: '', strategy: 'value', fill_value: '' };
    case 'limit': return { count: 100 };
    case 'custom_sql': return { expression: '' };
    default: return {};
  }
}

export default PipelinesPanel;
