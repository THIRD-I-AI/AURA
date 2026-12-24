import { afterEach, describe, expect, it, vi } from 'vitest';

import { connectorService } from '../api';

function mockFetchOnce(status: number, body: unknown) {
  globalThis.fetch = vi.fn().mockResolvedValue({
    ok: status >= 200 && status < 300,
    status,
    statusText: String(status),
    json: async () => body,
  }) as unknown as typeof fetch;
}

// BUG-391: GET /connections/{id}/schema reports a failure as HTTP 200
// {success:false, error, schema:{}}; the empty schema was returned, and the
// Connectors picker said "No tables found on this connection" instead of the error.
describe('connectorService.listTables', () => {
  afterEach(() => vi.restoreAllMocks());

  it('BUG-391: rejects with the server error when the schema read failed', async () => {
    mockFetchOnce(200, { success: false, error: 'connection refused', schema: {} });
    await expect(connectorService.listTables('c1')).rejects.toThrow('connection refused');
  });

  it('BUG-696: returns every table, not only the first 50 whose columns are sent along', async () => {
    mockFetchOnce(200, { success: true, schema: { orders: ['id'] }, tables: ['orders', 'the 51st'] });
    await expect(connectorService.listTables('c1')).resolves.toEqual(['orders', 'the 51st']);
  });
});
