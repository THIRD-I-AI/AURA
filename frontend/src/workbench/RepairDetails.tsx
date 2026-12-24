/* What a waiting repair does to the data, and its code: what a person has to know
   before deciding (BUG-644). Takes its colour and size from where it stands. */
import type { PendingRecovery } from '../services/api';

/* The server's times are UTC but do not say so. */
const localTime = (at: string) =>
  new Date(/Z|[+-]\d\d:\d\d$/.test(at) ? at : `${at}Z`).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' });

type Props = Pick<PendingRecovery, 'effect' | 'shim_code' | 'changes_data' | 'created_at'>;

export function RepairDetails({ effect, shim_code, changes_data, created_at }: Props) {
  return (
    <div className="flex flex-col gap-1 leading-snug">
      <p className="m-0 wrap-anywhere">{effect ?? 'This repair does not say what it does. Read its code before you decide.'}</p>
      {created_at && <p className="m-0 text-text-secondary">Waiting since {localTime(created_at)}</p>}
      {changes_data && shim_code && (
        <details>
          <summary className="w-fit cursor-pointer text-text-secondary outline-none hover:text-text-primary focus-visible:ring-[3px] focus-visible:ring-ring/50">
            Show the code
          </summary>
          <pre className="mt-1 mb-0 max-h-64 overflow-auto bg-sunken p-2 font-mono text-2xs text-text-primary">{shim_code}</pre>
        </details>
      )}
    </div>
  );
}
