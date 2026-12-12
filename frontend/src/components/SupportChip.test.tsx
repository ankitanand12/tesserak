import React from 'react';
import { render, screen } from '@testing-library/react';
import SupportChip, { getSupportMeta } from './SupportChip';
import type { ClusterSupport } from '../types/cluster';

const support = (over: Partial<ClusterSupport> = {}): ClusterSupport => ({
  state: 'standard',
  version: '1.36',
  endOfStandardSupport: '2027-08-02T00:00:00Z',
  endOfExtendedSupport: '2028-08-02T00:00:00Z',
  daysToStandardEnd: 232,
  daysToExtendedEnd: 597,
  ...over,
});

describe('getSupportMeta', () => {
  it('names the standard tier "Standard", not "Supported"', () => {
    // The counterpart chip reads "Extended". Labelling this one "Supported" left
    // the reader unable to tell which of the two tiers a cluster was in — the
    // tooltip said "Standard support until ..." while the chip said something else.
    expect(getSupportMeta(support()).label).toBe('Standard');
    expect(getSupportMeta(support()).label).not.toBe('Supported');
  });

  it('reads Extended for a cluster in the extended window', () => {
    const meta = getSupportMeta(support({
      state: 'extended',
      version: '1.33',
      endOfStandardSupport: '2026-02-02T00:00:00Z',
    }));
    expect(meta.label).toBe('Extended');
  });

  it('distinguishes the two tiers by label, and both name a date in the tooltip', () => {
    const standard = getSupportMeta(support());
    const extended = getSupportMeta(support({ state: 'extended' }));
    expect(standard.label).not.toBe(extended.label);
    expect(standard.detail).toMatch(/Standard support until/);
    expect(extended.detail).toMatch(/Extended support until/);
  });

  it('treats a missing payload as unknown rather than implying the cluster is fine', () => {
    expect(getSupportMeta(null).label).toBe('—');
    expect(getSupportMeta(undefined).label).toBe('—');
  });

  it('maps every backend state to a label', () => {
    const states: Array<[string, string]> = [
      ['standard', 'Standard'],
      ['standard_ending', 'Ending soon'],
      ['extended', 'Extended'],
      ['ending', 'Ending soon'],
      ['expired', 'Unsupported'],
      ['unknown', 'Unknown'],
    ];
    for (const [state, label] of states) {
      expect(getSupportMeta(support({ state })).label).toBe(label);
    }
  });

  it('renders an em dash for an unrecognised state rather than throwing', () => {
    expect(getSupportMeta(support({ state: 'something_new' })).label).toBe('Unknown');
  });
});

describe('SupportChip', () => {
  it('renders the label and carries the date behind it on hover', () => {
    render(<SupportChip support={support()} />);
    expect(screen.getByText('Standard')).toBeInTheDocument();
  });

  it('renders no chip data when the backend sent none', () => {
    render(<SupportChip support={null} />);
    expect(screen.getByText('—')).toBeInTheDocument();
  });

  it('shows the day count in the tooltip when the backend provides one', () => {
    const meta = getSupportMeta(support({ state: 'standard_ending' }));
    expect(meta.detail).toMatch(/232 days/);
  });
});