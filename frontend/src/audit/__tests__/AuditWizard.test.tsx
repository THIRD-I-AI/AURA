import { afterEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';

const navigate = vi.fn();
vi.mock('react-router-dom', async (orig) => ({ ...(await orig() as object), useNavigate: () => navigate }));

import { AuditWizard } from '../AuditWizard';
import { auditApi } from '../auditApi';

function csvFile() {
  return new File(['protected_class,approved,income,officer\n1,0,50000,A\n0,1,60000,B\n'], 'loans.csv', { type: 'text/csv' });
}

describe('AuditWizard (audit your own data)', () => {
  afterEach(() => { vi.restoreAllMocks(); navigate.mockClear(); });

  it('renders the Stepper with the current step marked', () => {
    render(<MemoryRouter><AuditWizard /></MemoryRouter>);
    expect(screen.getByText('Upload').closest('li')!.className).toContain('ui-step--current');
  });

  // BUG-149: the wizard's nav buttons used to import the legacy ../ui/Button
  // (hand-written .ui-btn classes, a plain outline focus style), one screen
  // after AuditFrontDoor's Retry button which already used the ui-kit
  // Button. Only the ui-kit component stamps data-slot="button" — assert
  // that marker instead of a CSS class, so this survives incidental
  // restyling and only breaks if the wrong component comes back.
  // BUG-152: wizard failures were bare <p>s — silent to assistive tech.
  it('announces an upload failure as an alert', async () => {
    vi.spyOn(auditApi, 'uploadDataset').mockRejectedValue(new Error('disk full'));
    const user = userEvent.setup();
    render(<MemoryRouter><AuditWizard /></MemoryRouter>);
    await user.upload(screen.getByTestId('wizard-file-input'), csvFile());
    const alert = await screen.findByRole('alert');
    expect(alert).toHaveAttribute('data-testid', 'wizard-upload-error');
    expect(alert).toHaveTextContent('disk full');
  });

  it('announces a run failure as an alert and leaves Run audit available to retry', async () => {
    vi.spyOn(auditApi, 'uploadDataset').mockResolvedValue({ filename: 'loans.csv' });
    vi.spyOn(auditApi, 'runDataAudit').mockRejectedValue(new Error('engine offline'));
    const user = userEvent.setup();
    render(<MemoryRouter><AuditWizard /></MemoryRouter>);
    await user.upload(screen.getByTestId('wizard-file-input'), csvFile());
    await waitFor(() => expect(screen.getByTestId('wizard-next')).toBeEnabled());
    await user.click(screen.getByTestId('wizard-next'));
    await user.selectOptions(screen.getByTestId('map-treatment'), 'protected_class');
    await user.selectOptions(screen.getByTestId('map-outcome'), 'approved');
    await user.click(screen.getByTestId('confounder-income'));
    await user.click(screen.getByTestId('wizard-next'));
    await user.click(screen.getByTestId('wizard-run'));

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveAttribute('data-testid', 'wizard-run-error');
    expect(alert).toHaveTextContent('engine offline');
    await waitFor(() => expect(screen.getByTestId('wizard-run')).toBeEnabled());
  });

  // BUG-646: the page said "nothing is shared until you run the audit" and uploaded the file at once.
  it('says that the file is uploaded as soon as it is picked, which is what happens', async () => {
    const upload = vi.spyOn(auditApi, 'uploadDataset').mockResolvedValue({ filename: 'loans.csv' });
    const user = userEvent.setup();
    render(<MemoryRouter><AuditWizard /></MemoryRouter>);
    expect(screen.getByTestId('wizard-step-upload')).toHaveTextContent('uploaded to your workspace as soon as you pick it');
    await user.upload(screen.getByTestId('wizard-file-input'), csvFile());
    await waitFor(() => expect(upload).toHaveBeenCalledTimes(1));
  });

  it('the Next button renders through the shared ui-kit Button, not the legacy one', async () => {
    vi.spyOn(auditApi, 'uploadDataset').mockResolvedValue({ filename: 'loans.csv' });
    const user = userEvent.setup();
    render(<MemoryRouter><AuditWizard /></MemoryRouter>);
    await user.upload(screen.getByTestId('wizard-file-input'), csvFile());
    await waitFor(() => expect(screen.getByTestId('wizard-next')).toBeEnabled());
    expect(screen.getByTestId('wizard-next')).toHaveAttribute('data-slot', 'button');
  });

  it('uploads a CSV, maps columns, and runs the audit', async () => {
    vi.spyOn(auditApi, 'uploadDataset').mockResolvedValue({ filename: 'loans.csv' });
    const run = vi.spyOn(auditApi, 'runDataAudit').mockResolvedValue({ job_id: 'audit_42' });
    const user = userEvent.setup();
    render(<MemoryRouter><AuditWizard /></MemoryRouter>);

    await user.upload(screen.getByTestId('wizard-file-input'), csvFile());
    await waitFor(() => expect(screen.getByTestId('wizard-preview')).toBeInTheDocument());
    await waitFor(() => expect(auditApi.uploadDataset).toHaveBeenCalled());
    await waitFor(() => expect(screen.getByTestId('wizard-next')).toBeEnabled());
    await user.click(screen.getByTestId('wizard-next'));

    await user.selectOptions(screen.getByTestId('map-treatment'), 'protected_class');
    await user.selectOptions(screen.getByTestId('map-outcome'), 'approved');
    await user.click(screen.getByTestId('confounder-income'));
    await user.click(screen.getByTestId('wizard-next'));

    await user.click(screen.getByTestId('wizard-run'));
    await waitFor(() => expect(run).toHaveBeenCalledWith(expect.objectContaining({
      uploaded_file: 'loans.csv', treatment: 'protected_class', outcome: 'approved', confounders: ['income'],
    })));
    await waitFor(() => expect(navigate).toHaveBeenCalledWith('/audit/audit_42'));
  });

  it('an earlier upload finishing late does not replace the file the user picked since', async () => {
    // The first (wrong) file's upload is slow; the user replaces it and the second
    // upload finishes first. The audit must run on the second file.
    let finishFirst!: (v: { filename: string }) => void;
    vi.spyOn(auditApi, 'uploadDataset')
      .mockImplementationOnce(() => new Promise((resolve) => { finishFirst = resolve; }))
      .mockResolvedValueOnce({ filename: 'loans.csv' });
    const run = vi.spyOn(auditApi, 'runDataAudit').mockResolvedValue({ job_id: 'audit_7' });
    const user = userEvent.setup();
    render(<MemoryRouter><AuditWizard /></MemoryRouter>);

    const wrong = new File([['protected_class,approved,income,officer', '1,0,1,A', ''].join('\n')], 'big_wrong.csv', { type: 'text/csv' });
    await user.upload(screen.getByTestId('wizard-file-input'), wrong);
    await user.upload(screen.getByTestId('wizard-file-input'), csvFile());
    await waitFor(() => expect(screen.getByTestId('wizard-next')).toBeEnabled());

    finishFirst({ filename: 'big_wrong.csv' });   // the stale upload lands last

    await user.click(screen.getByTestId('wizard-next'));
    await user.selectOptions(screen.getByTestId('map-treatment'), 'protected_class');
    await user.selectOptions(screen.getByTestId('map-outcome'), 'approved');
    await user.click(screen.getByTestId('confounder-income'));
    await user.click(screen.getByTestId('wizard-next'));
    await user.click(screen.getByTestId('wizard-run'));

    await waitFor(() => expect(run).toHaveBeenCalledWith(expect.objectContaining({ uploaded_file: 'loans.csv' })));
  });

  it('cannot advance while the newly picked file is still uploading', async () => {
    let finish!: (v: { filename: string }) => void;
    vi.spyOn(auditApi, 'uploadDataset')
      .mockResolvedValueOnce({ filename: 'first.csv' })
      .mockImplementationOnce(() => new Promise((resolve) => { finish = resolve; }));
    const user = userEvent.setup();
    render(<MemoryRouter><AuditWizard /></MemoryRouter>);

    await user.upload(screen.getByTestId('wizard-file-input'), csvFile());
    await waitFor(() => expect(screen.getByTestId('wizard-next')).toBeEnabled());
    await user.upload(screen.getByTestId('wizard-file-input'), csvFile());

    expect(screen.getByTestId('wizard-next')).toBeDisabled();
    finish({ filename: 'second.csv' });
    await waitFor(() => expect(screen.getByTestId('wizard-next')).toBeEnabled());
  });

  it('blocks advancing past mapping until the mapping is valid', async () => {
    vi.spyOn(auditApi, 'uploadDataset').mockResolvedValue({ filename: 'loans.csv' });
    const user = userEvent.setup();
    render(<MemoryRouter><AuditWizard /></MemoryRouter>);
    await user.upload(screen.getByTestId('wizard-file-input'), csvFile());
    await waitFor(() => screen.getByTestId('wizard-preview'));
    await waitFor(() => expect(screen.getByTestId('wizard-next')).toBeEnabled());
    await user.click(screen.getByTestId('wizard-next'));
    expect(screen.getByTestId('wizard-next')).toBeDisabled();
    expect(screen.getByTestId('err-treatment')).toBeInTheDocument();
  });

  it('blocks a >2-category treatment (backend needs a binary contrast)', async () => {
    vi.spyOn(auditApi, 'uploadDataset').mockResolvedValue({ filename: 'compas.csv' });
    const user = userEvent.setup();
    // race has 3 categories → backend rejects (not binary).
    const file = new File(['race,recid,priors\nAfrican-American,1,3\nCaucasian,0,1\nHispanic,1,2\n'], 'compas.csv', { type: 'text/csv' });
    render(<MemoryRouter><AuditWizard /></MemoryRouter>);
    await user.upload(screen.getByTestId('wizard-file-input'), file);
    await waitFor(() => screen.getByTestId('wizard-preview'));
    await waitFor(() => expect(screen.getByTestId('wizard-next')).toBeEnabled());
    await user.click(screen.getByTestId('wizard-next'));

    await user.selectOptions(screen.getByTestId('map-treatment'), 'race');
    await user.selectOptions(screen.getByTestId('map-outcome'), 'recid');
    await user.click(screen.getByTestId('confounder-priors'));
    expect(screen.getByTestId('err-treatment')).toHaveTextContent(/two groups|binary/i);
    expect(screen.getByTestId('wizard-next')).toBeDisabled();
  });

  it('ALLOWS a 2-category string treatment (backend auto-encodes) and shows a note', async () => {
    vi.spyOn(auditApi, 'uploadDataset').mockResolvedValue({ filename: 'compas.csv' });
    const user = userEvent.setup();
    // race has exactly 2 categories → backend auto-encodes to 0/1; must NOT block.
    const file = new File(['race,recid,priors\nAfrican-American,1,3\nCaucasian,0,1\nAfrican-American,0,2\n'], 'compas.csv', { type: 'text/csv' });
    render(<MemoryRouter><AuditWizard /></MemoryRouter>);
    await user.upload(screen.getByTestId('wizard-file-input'), file);
    await waitFor(() => screen.getByTestId('wizard-preview'));
    await waitFor(() => expect(screen.getByTestId('wizard-next')).toBeEnabled());
    await user.click(screen.getByTestId('wizard-next'));

    await user.selectOptions(screen.getByTestId('map-treatment'), 'race');
    await user.selectOptions(screen.getByTestId('map-outcome'), 'recid');
    await user.click(screen.getByTestId('confounder-priors'));
    expect(screen.queryByTestId('err-treatment')).not.toBeInTheDocument();
    expect(screen.getByTestId('note-treatment')).toHaveTextContent(/auto-encoded/i);
    expect(screen.getByTestId('wizard-next')).toBeEnabled();
  });
});
