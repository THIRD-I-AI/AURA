/* Shared shape types for the Cockpit board's extracted panels. */
import type { ChartSpec } from '../../components/RechartsVisualization';
import type { PendingRecovery, VerificationResult } from '../../services/api';

export type Msg = {
  q: string;
  sql?: string;
  critic?: string;
  columns?: string[];
  rows?: string[][];
  data?: Record<string, unknown>[];
  chartSpec?: ChartSpec | null;
  verification?: VerificationResult | null;
  answer?: string;
};
export type Heal = {
  id: string; title: string; check: string; safe: boolean; sub: string;
  repair: PendingRecovery;
  state: 'pending' | 'deployed' | 'rejected'; resolution?: string;
};
export type FeedEv = { time: string; k: string; color: string; t: string };
export type HistoryEntry = { time: string; q: string; engine: string; status: string; cost: string; dur: string; by: string };

export type CfState =
  | { status: 'idle' }
  | { status: 'running'; stageIdx: number }
  | { status: 'done'; nFindings: number | null; materiality: string | null; hash: string | null; verifyUrl: string | null; raw: string }
  | { status: 'error'; message: string };
