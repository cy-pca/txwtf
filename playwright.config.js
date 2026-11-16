const { defineConfig, devices } = require('@playwright/test');

module.exports = defineConfig({
  testDir: './frontend/playwright',
  // 90s, raised from 45s.
  //
  // Nine tests failed at 49-52s -- just over the old budget -- while ~55
  // others passed in 20-40s. The failures correlate exactly with typing into
  // form fields: in invite-codes.spec.js the four that call page.fill (2, 9,
  // 5 and 6 times) all failed and the seven that never fill all passed. Each
  // fill runs actionability checks and waits, and every test pays a page load
  // that pulls Bulma, FontAwesome, Quill, ApexCharts, hls.js, es-module-shims
  // and libsodium from three external CDNs.
  //
  // Blocking those origins looks like the better fix and is not: Bulma comes
  // from cdn.jsdelivr.net (txwtf/static/index.html:7), and without it the
  // is-hidden class stops applying, so every visibility assertion in the
  // suite inverts.
  // 180s, raised from 90s, because the runners differ in speed by about 2x and
  // the budget was effectively calibrated to the fast one. With workers pinned
  // to 4 so the comparison is fair, the SAME commit gave:
  //
  //   catx-03-org   31m55s    2 failures
  //   star-00       62m19s   39 failures
  //
  // and 37 of those 39 sat exactly at the 90s budget. That is not 39 broken
  // tests, it is one slow machine: the identical suite passes on the faster
  // host. Whichever runner takes the job, the tests need to fit.
  //
  // This costs less wall-clock than it looks. A timeout burns the entire
  // budget, so tests that currently waste 90s and fail will finish in well
  // under that and pass, and the total run gets shorter rather than longer.
  // The step timeout still bounds the whole thing, so a genuine hang is
  // caught -- just later.
  timeout: 180 * 1000,
  // Deliberately no retries even under CI. This lane spent months reporting
  // green while executing nothing; the first thing it owes us now is an
  // honest signal, and retries would blur flaky and broken back together.
  retries: 0,
  // Pinned, because the default is half the machine's cores while the whole
  // suite drives ONE backend container. That made the score depend on which
  // runner picked the job rather than on the code:
  //
  //   star-00       default workers   62m   9 failures
  //   catx-03-org   default workers   31m  51 failures
  //
  // The worse run being the faster one is the tell -- more workers finished
  // sooner while starving each other, and posts.spec.js:17 went from passing
  // in 39.5s to burning its whole budget without its code changing.
  //
  // 4 is chosen to match the behaviour of the runner that produces the good
  // result, not tuned for speed. When the bottleneck is a single shared
  // backend, extra workers do not buy throughput, they convert it into
  // timeouts. The step budget below was raised to suit; if this lane is ever
  // made to scale, give the backend more capacity first, then raise this.
  workers: 4,
  reporter: [
    ['list'],
    ['html', { outputFolder: 'frontend/playwright-report', open: 'never' }]
  ],
  use: {
    baseURL: process.env.PLAYWRIGHT_TEST_BASE_URL || 'http://localhost:8087',
    // Trace is the one that earns its keep: it carries the DOM snapshot,
    // network log and console for each failed test, and the error-context.md
    // it produces is what actually root-caused every SPA failure in #203/#206.
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
    // Video off. It was the bulk of a report that reached 561MB on a
    // many-failure run -- 2.7GB of Actions storage accumulated in three days
    // once the artifact path was fixed and uploads actually started working.
    // Nothing in the diagnosis so far used the video; the trace already
    // replays the DOM, which is more useful for an assertion failure than
    // watching it happen.
    video: 'off',
    headless: true
  },
  projects: [
    {
      name: 'chromium',
      use: { ...devices['Desktop Chrome'] }
    }
  ]
});
