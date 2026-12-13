import { screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import { ErrorBanner } from '../components/ErrorBanner';
import type { ErrorCode } from '../api';
import { renderWithLanguage } from '../test/render';

const tryAgain = () => screen.queryByRole('button', { name: 'Try again' });
const openCompare = () => screen.queryByRole('button', { name: 'Compare prices' });

describe('ErrorBanner', () => {
  it.each<ErrorCode>([
    'ai_unavailable',
    'ai_timeout',
    'generation_failed',
    'rate_limited',
    'network_error',
  ])('offers to try again for %s', async code => {
    const onRetry = vi.fn();
    renderWithLanguage(
      <ErrorBanner code={code} onDismiss={vi.fn()} onRetry={onRetry} onOpenCompare={vi.fn()} />
    );

    await userEvent.setup().click(tryAgain()!);
    expect(onRetry).toHaveBeenCalledOnce();
    expect(openCompare()).toBeNull();
  });

  it.each<ErrorCode>([
    'not_enough_products',
    'validation_error',
    'unknown_store',
    'daily_limit',
    'generation_unavailable',
  ])('has no retry for %s', code => {
    renderWithLanguage(<ErrorBanner code={code} onDismiss={vi.fn()} onRetry={vi.fn()} />);

    expect(tryAgain()).toBeNull();
    expect(screen.getAllByRole('button', { name: 'Dismiss' })).toHaveLength(2);
  });

  it('points to price comparison when generation is unavailable', async () => {
    const onOpenCompare = vi.fn();
    renderWithLanguage(
      <ErrorBanner
        code="generation_unavailable"
        onDismiss={vi.fn()}
        onRetry={vi.fn()}
        onOpenCompare={onOpenCompare}
      />
    );

    expect(screen.getByRole('alert').textContent).toContain(
      'Plan generation is temporarily unavailable. Price comparison still works.'
    );
    await userEvent.setup().click(openCompare()!);
    expect(onOpenCompare).toHaveBeenCalledOnce();
  });
});
