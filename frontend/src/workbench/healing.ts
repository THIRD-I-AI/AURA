/* Words shared by the places that list repairs, waiting or made: the cockpit card, the
   Healing Queue view, the terminal's pipeline deck and a pipeline's result. */
import { APPROVAL_DAYS, type HealRepair, type PendingRecovery } from '../services/api';

/* The workspace's id in front of a source says nothing to the person reading it. */
export const sourceName = ({ source_id, drift_event_id }: Pick<PendingRecovery, 'source_id' | 'drift_event_id'>) =>
  source_id?.replace(/^.*?::/, '') || drift_event_id;

/* The server's times are UTC but do not say so. */
export const localTime = (at: string, options: Intl.DateTimeFormatOptions = { dateStyle: 'medium', timeStyle: 'short' }) =>
  new Date(/Z|[+-]\d\d:\d\d$/.test(at) ? at : `${at}Z`).toLocaleString([], options);

export const localDay = (at: string) => localTime(at, { dateStyle: 'medium' });

/* What is known about a waiting repair before anyone decides. */
export const checkResult = ({ proposal, validation_passed: passed }: Pick<PendingRecovery, 'proposal' | 'validation_passed'>) => {
  if (proposal) return `${proposal.rows_held.toLocaleString()} rows held`;
  return passed === null ? 'not tested' : passed ? 'passed its test run' : 'failed its test run';
};

/* No load can tell a change of unit from a currency conversion near the factor, and none can later. */
export const UNIT_VOUCH = `Approve only if whoever sends this data confirmed that the unit changed and the currency did not. The approval lasts ${APPROVAL_DAYS} days, and AURA may not notice a change of currency in that time.`;

/* Asked before the second click. A "repair" that changes nothing can only be dismissed. */
export const decisionQuestion = (approve: boolean, { changes_data, proposal }: Pick<PendingRecovery, 'changes_data' | 'proposal'>) => {
  if (approve) return proposal ? UNIT_VOUCH : 'Run this on every new batch from this source, until one arrives that is right without it?';
  if (proposal) return 'Reject this repair? Loads that need it stay held, and AURA does not ask again. You can still approve it in the Healing Queue.';
  if (changes_data) return 'Drop this repair and leave the data as it is? The next batch with the same problem asks again.';
  return 'Take this off the list? The next batch with the same problem brings it back.';
};

const TYPE_WORDS: Record<string, string> = { int: 'whole numbers', float: 'numbers', str: 'text', bool: 'true or false' };

/* What a repair did to the data of a run. */
export const repairMade = ({ type, column, proof = {} }: HealRepair) => {
  if (type === 'rename' && proof.from) return `Column '${proof.from}' got its name '${column}' back.`;
  if (type === 'retype' && proof.to) return `Column '${column}' was turned back into ${TYPE_WORDS[proof.to] ?? proof.to}.`;
  if (type === 'rescale' && proof.factor) {
    return `Column '${column}' was ${proof.factor >= 1 ? `divided by ${proof.factor}` : `multiplied by ${Number((1 / proof.factor).toPrecision(12))}`}.`;
  }
  if (type === 'new_column') return `Column '${column}' is new and was kept.`;
  return `Column '${column}' was repaired (${type}).`;
};
