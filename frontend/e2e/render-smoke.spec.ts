import { test, expect, type Page } from '@playwright/test';

/**
 * Render smoke for the terminal command decks. Runs against the built app
 * served by `vite preview` with NO backend, so every panel must degrade to an
 * honest empty / offline / awaiting-data state rather than crash or render to
 * a zero-size box.
 *
 * The auth gate (ProtectedRoute) bounces anonymous visitors to /login, so we
 * seed a decodable, non-expired JWT-shaped token under the storage key the app
 * reads (`aura.authToken`). decodeAuthToken only inspects the claims segment
 * and the `exp` field, so an unsigned token with a far-future exp is enough.
 */
const TOKEN_KEY = 'aura.authToken';

function seedToken(): string {
  const claims = {
    sub: 'e2e-smoke',
    name: 'E2E Smoke',
    org_id: 'org-e2e',
    exp: Math.floor(Date.now() / 1000) + 3600,
  };
  const b64 = Buffer.from(JSON.stringify(claims)).toString('base64');
  return `h.${b64}.s`;
}

async function gotoAuthed(page: Page, path: string): Promise<void> {
  const token = seedToken();
  await page.addInitScript(
    ([key, value]) => window.localStorage.setItem(key, value),
    [TOKEN_KEY, token],
  );
  await page.goto(path);
}

test.describe('pipeline command deck renders with real layout', () => {
  test('DAG SVG has a non-zero, unclipped bounding box', async ({ page }) => {
    await gotoAuthed(page, '/app/terminal?panel=pipeline');

    const panel = page.getByTestId('pipeline-panel');
    await expect(panel).toBeVisible();

    const svg = page.locator('svg.pl-graph');
    await expect(svg).toBeVisible();

    // THE invisible-DAG catch: jsdom reports 0x0; real Chromium does not.
    const box = await svg.boundingBox();
    expect(box, 'DAG SVG must have a layout box').not.toBeNull();
    expect(box!.width).toBeGreaterThan(50);
    expect(box!.height).toBeGreaterThan(50);

    // Fit-to-width: the DAG spans (nearly) the full wrap width, never the old
    // fixed 1280px overflow. It is responsive, not a clipped fixed-px canvas.
    const wrap = page.locator('.pl-graph-wrap');
    const wrapBox = await wrap.boundingBox();
    expect(wrapBox).not.toBeNull();
    expect(box!.width).toBeLessThanOrEqual(wrapBox!.width + 2);
    // fills the wrap width (minus padding) or its native max — not a floating letterbox
    expect(box!.width).toBeGreaterThanOrEqual(Math.min(wrapBox!.width - 40, 1200));
    // Vertical scroll is allowed by design (LtR flow read at a readable size),
    // so the height may exceed the wrap; we only require a real layout box.
  });

  test('status glyphs are honest: monitored-but-offline services never read as unmonitored', async ({ page }) => {
    await gotoAuthed(page, '/app/terminal?panel=pipeline');
    await expect(page.getByTestId('pipeline-panel')).toBeVisible();

    // With no backend, monitored services must show the 'unknown' glyph (◌),
    // never the 'unmonitored' one (·). At least one 'unknown' must appear.
    const glyphs = await page.locator('text.pl-node-glyph').allTextContents();
    expect(glyphs.length).toBeGreaterThan(0);
    expect(glyphs).toContain('◌');
  });
});

test.describe('workbench grids get their own columns (BUG-639)', () => {
  test.use({ viewport: { width: 1440, height: 900 } });

  test('the cockpit tiles fill the row and the radar text has room to read', async ({ page }) => {
    await gotoAuthed(page, '/workbench');

    // A global `.grid` rule once gave every grid of the app twelve columns: six tiles filled half the row, and the
    // radar's text ran down a 98px strip. No unit test sees that: jsdom does no layout.
    const stats = page.getByTestId('wb-stats');
    await expect(stats).toBeVisible();
    const row = (await stats.boundingBox())!;
    const last = (await stats.locator('> *').last().boundingBox())!;
    expect(last.x + last.width).toBeGreaterThan(row.x + row.width - 2);

    const text = (await page.getByTestId('wb-radar').locator('> *').last().boundingBox())!;
    expect(text.width).toBeGreaterThan(400);
  });

  test('on a phone the radar sits above its text and nothing runs off the screen', async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await gotoAuthed(page, '/workbench');

    const parts = page.getByTestId('wb-radar').locator('> *');
    await expect(parts.first()).toBeVisible();
    const radar = (await parts.first().boundingBox())!;
    const text = (await parts.last().boundingBox())!;
    expect(text.y).toBeGreaterThan(radar.y + radar.height / 2);

    // The page hides sideways overflow, so what is cut off has to be asked of each element.
    const cutOff = await page.locator('#wb-main').evaluate((main) => [...main.querySelectorAll('*')]
      .filter((el) => el.getBoundingClientRect().right > window.innerWidth + 1 && !el.closest('.overflow-x-auto'))
      .map((el) => el.textContent));
    expect(cutOff).toEqual([]);
  });
});

/* Runs in the page: text under 11 px, or under WCAG AA contrast (4.5:1, or 3:1 from 24 px) on what its ancestors
   paint behind it. */
function hardToRead(): string[] {
  const context = document.createElement('canvas').getContext('2d', { willReadFrequently: true })!;
  const rgba = (color: string): number[] => {
    context.clearRect(0, 0, 1, 1);
    context.fillStyle = color;
    context.fillRect(0, 0, 1, 1);
    const [r, g, b, a] = context.getImageData(0, 0, 1, 1).data;
    return [r, g, b, a / 255];
  };
  const over = (top: number[], bottom: number[]) => bottom.map((v, i) => top[i] * top[3] + v * (1 - top[3]));
  const luminance = (rgb: number[]) => {
    const [r, g, b] = rgb.map((v) => (v / 255 <= 0.03928 ? v / 255 / 12.92 : ((v / 255 + 0.055) / 1.055) ** 2.4));
    return 0.2126 * r + 0.7152 * g + 0.0722 * b;
  };
  const background = (element: Element | null): number[] => {
    if (!element) return [255, 255, 255];
    const color = rgba(getComputedStyle(element).backgroundColor);
    return color[3] === 1 ? color.slice(0, 3) : over(color, background(element.parentElement));
  };

  const found: string[] = [];
  const texts = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  while (texts.nextNode()) {
    const text = texts.currentNode.textContent!.trim();
    const element = texts.currentNode.parentElement!;
    if (!text || !element.checkVisibility() || element.closest('svg, :disabled, [aria-hidden="true"], [role="img"]')) continue;
    const { color, fontSize } = getComputedStyle(element);
    if (parseFloat(fontSize) < 11) found.push(`${fontSize} "${text.slice(0, 40)}"`);
    const ground = background(element);
    const [lighter, darker] = [luminance(over(rgba(color), ground)), luminance(ground)].sort((a, b) => b - a);
    const ratio = (lighter + 0.05) / (darker + 0.05);
    if (ratio < (parseFloat(fontSize) >= 24 ? 3 : 4.5)) found.push(`${ratio.toFixed(2)}:1 "${text.slice(0, 40)}"`);
  }
  return found;
}

test.describe('classes do what they say (BUG-641)', () => {
  test('text-base is a size, and a form label follows its own classes', async ({ page }) => {
    await page.goto('/login');
    const drawn = await page.evaluate(() => {
      const box = document.body.appendChild(document.createElement('div'));
      box.style.fontSize = '30px';
      box.innerHTML = '<p class="text-base">x</p><label class="flex text-base">x</label><p class="text-2xl">x</p>';
      return [...box.children].map((element) => {
        const { fontSize, display, textTransform } = getComputedStyle(element);
        return `${fontSize} ${display} ${textTransform}`;
      });
    });
    expect(drawn).toEqual(['14px block none', '14px flex none', '22px block none']);
  });
});

test.describe('text is large enough and stands out from its background (BUG-640)', () => {
  test.use({ reducedMotion: 'reduce' });

  for (const theme of ['light', 'dark']) {
    test(`on every screen in the ${theme} theme`, async ({ page }) => {
      await page.addInitScript((value) => window.localStorage.setItem('aura-theme', value), theme);
      const problems: Record<string, string[]> = {};
      const look = async (screen: string) => {
        const found = await page.evaluate(hardToRead);
        if (found.length > 0) problems[screen] = found;
      };

      for (const path of ['/', '/login', '/signup', '/audit/new', '/verify/unknown']) {
        await page.goto(path, { waitUntil: 'networkidle' });
        await look(path);
      }

      await gotoAuthed(page, '/app/terminal');
      await expect(page.getByText('Constellation').first()).toBeVisible();
      await look('/app/terminal');

      await gotoAuthed(page, '/workbench');
      const views = page.locator('.aw-nav-item').filter({ hasNotText: 'Terminal' });
      await expect(views.first()).toBeVisible();
      expect(await page.evaluate(() => document.documentElement.dataset.theme)).toBe(theme);
      for (let i = 0; i < (await views.count()); i += 1) {
        await views.nth(i).click();
        await page.waitForLoadState('networkidle');
        await look(`workbench: ${await views.nth(i).innerText()}`);
      }

      expect(problems).toEqual({});
    });
  }
});
