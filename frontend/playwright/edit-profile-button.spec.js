/**
 * Regression tests for the icon-only "Edit Profile" button (#support 293, PR #94),
 * updated for the #336 redesign (PR #129, commit 405c26b).
 *
 * #293 gave the edit affordance its own #profile-screen-edit-bar row above the
 * profile card, styled is-small. #336 deliberately superseded that: the edit
 * button moved into the shared #profile-screen-action-bar alongside
 * follow/message/block, and the whole row became is-rounded icon-only buttons.
 * #profile-screen-edit-bar no longer exists in the app, so the assertions that
 * looked for it were testing a design that had been replaced.
 *
 * What survives from #293, and is what these tests actually protect, is the
 * accessibility contract: the button shows no visible text, so its accessible
 * name has to come from aria-label/title. That is not cosmetic -- it is the
 * only name a screen reader gets. It is also enforced by the layout:
 * .profile-card-actions .button is 2.5em wide with no horizontal padding
 * (txwtf/static/css/app.css:4351), so a visible label cannot fit.
 *
 * The show/hide gating happens in renderProfile() based on
 * state.user.id === profile.id; that comparison is unit-friendly to stub
 * in the page evaluator.
 */
const { test, expect } = require('./fixtures');

async function bootstrap(page) {
    await page.route('**/*', async (route) => {
        const req = route.request();
        if (req.resourceType() === 'fetch' || req.resourceType() === 'xhr') {
            await route.fulfill({ status: 200, contentType: 'application/json', body: '{}' });
        } else {
            await route.continue();
        }
    });
    await page.goto('/app');
}

test.describe('Profile edit button (#293)', () => {
    test('button is rounded + light styled', async ({ page }) => {
        await bootstrap(page);
        const btn = page.locator('#profile-screen-edit-btn');
        await expect(btn).toHaveClass(/\bbutton\b/);
        // is-rounded, not is-small: #336 restyled the whole action row.
        await expect(btn).toHaveClass(/\bis-rounded\b/);
        await expect(btn).toHaveClass(/\bis-light\b/);
    });

    test('button is icon-only with no visible text label', async ({ page }) => {
        await bootstrap(page);
        const icon = page.locator('#profile-screen-edit-btn span.icon');
        await expect(icon).toHaveCount(1);

        // No literal "Edit Profile" text content inside the button (icon-only).
        const text = await page.locator('#profile-screen-edit-btn').evaluate(
            (el) => el.textContent.trim()
        );
        expect(text).toBe('');

        // Accessible name still comes from aria-label so screen readers get it.
        await expect(page.locator('#profile-screen-edit-btn')).toHaveAttribute(
            'aria-label', /edit profile/i
        );
        await expect(page.locator('#profile-screen-edit-btn')).toHaveAttribute(
            'title', /edit profile/i
        );
    });

    test('action bar right-aligns, starts hidden, and holds the edit button', async ({ page }) => {
        await bootstrap(page);

        const layout = await page.evaluate(() => {
            // #336 merged the old #profile-screen-edit-bar into this shared row,
            // so that is what the layout contract applies to now.
            const bar = document.getElementById('profile-screen-action-bar');
            if (!bar) return null;
            const btn = document.getElementById('profile-screen-edit-btn');
            return {
                hasHidden: bar.classList.contains('is-hidden'),
                rightAligned: bar.classList.contains('profile-card-actions')
                    && bar.classList.contains('is-justify-content-flex-end'),
                containsEditButton: !!btn && bar.contains(btn),
                // The property that actually matters: the bar must not live
                // inside #profile-screen-content, whose markup is rebuilt when
                // the profile renders. Buttons in there get destroyed after
                // their handlers are wired up.
                //
                // The previous check was closest('.profile-card, #profile-card').
                // Neither selector matches anything in the app, so it returned
                // null and the assertion passed no matter where the bar sat --
                // it could not have caught the very regression it guards.
                insideRewrittenContent: !!bar.closest('#profile-screen-content'),
            };
        });

        expect(layout, '#profile-screen-action-bar must exist').not.toBeNull();
        expect(layout.hasHidden, 'action bar must start hidden').toBe(true);
        expect(layout.rightAligned, 'action bar must right-align via flex').toBe(true);
        expect(layout.containsEditButton, 'edit button must live in the action bar').toBe(true);
        expect(
            layout.insideRewrittenContent,
            'action bar must sit OUTSIDE #profile-screen-content, which gets rebuilt'
        ).toBe(false);
    });

    test('every action-row button has an accessible name', async ({ page }) => {
        // The regression that broke these tests replaced the icon-only buttons
        // with labelled ones and dropped aria-label from all four, so guard the
        // whole row rather than just the edit button that happened to be
        // covered.
        await bootstrap(page);

        for (const id of [
            'profile-screen-follow-btn',
            'profile-screen-dm-btn',
            'profile-screen-block-btn',
            'profile-screen-edit-btn',
        ]) {
            const btn = page.locator(`#${id}`);
            await expect(btn, `${id} must be icon-only`).toHaveText('');
            await expect(btn, `${id} needs an aria-label`).toHaveAttribute('aria-label', /\S/);
            await expect(btn, `${id} needs a title`).toHaveAttribute('title', /\S/);
        }
    });
});
