/** The real result of AURA's COMPAS scenario: 5,278 ProPublica records, race
 *  -> two-year recidivism, adjusted for prior offenses and age (run 2026-10-28,
 *  estimators double ML and TMLE; IV had no instrument in this scenario). */
export const COMPAS = {
  records: '5,278',
  rawGap: '+13.2',
  estimates: [
    { method: 'Double machine learning', point: '+2.4', ci: '−3.0 to +7.8' },
    { method: 'Targeted max. likelihood', point: '+2.3', ci: '−0.5 to +5.0' },
  ],
  // The four checks. The last one asks what is left of the effect if a hidden factor is as
  // strong as the strongest measured one, here the prior offenses. Nothing is left.
  checks: [
    { name: 'Placebo treatment', result: 'passed' },
    { name: 'Random common cause', result: 'passed' },
    { name: 'Data subset', result: 'passed' },
    { name: 'Hidden confounder', result: 'fragile to hidden confounding' },
  ],
  // The engine's own sentence, word for word.
  verdict: 'No material disparate impact detected after causal adjustment.',
} as const;
