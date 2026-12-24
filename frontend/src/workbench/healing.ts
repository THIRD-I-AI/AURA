/* Words shared by the two places that list repairs waiting for a person: the cockpit
   card and the Healing Queue view. */

export const testResult = (passed: boolean | null) =>
  passed === null ? 'not tested' : passed ? 'passed its test run' : 'failed its test run';
