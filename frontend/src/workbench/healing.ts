/* Words shared by the places that list repairs waiting for a person: the cockpit card,
   the Healing Queue view and the terminal's pipeline deck. */

export const testResult = (passed: boolean | null) =>
  passed === null ? 'not tested' : passed ? 'passed its test run' : 'failed its test run';

/* Asked before the second click. A "repair" that changes nothing can only be dismissed. */
export const decisionQuestion = (approve: boolean, changesData: boolean) => {
  if (approve) return 'Run this on every new batch from this source, until one arrives that is right without it?';
  if (changesData) return 'Drop this repair and leave the data as it is? The next batch with the same problem asks again.';
  return 'Take this off the list? The next batch with the same problem brings it back.';
};
