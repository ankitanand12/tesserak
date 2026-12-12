import React from 'react';
import { Chip, Tooltip } from '@mui/material';
import type { ClusterSupport } from '../types/cluster';

/** Support-window presentation for one cluster's Kubernetes version.
 *
 *  Shared by the Clusters list and the cluster workspace so the two surfaces cannot
 *  disagree about what a state means or what to call it. Everything here is derived
 *  from the backend's `state` and dates; nothing is computed client-side, so the
 *  server stays the single source of truth for what AWS supports and until when.
 *
 *  `unknown` is a real answer, not a missing one: it means the version could not be
 *  placed against AWS's catalog, and the chip must say so rather than imply the
 *  cluster is fine.
 */

const formatDate = (value?: string | null) => {
  if (!value) return '';
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return '';
  return parsed.toISOString().slice(0, 10);
};

export interface SupportMeta {
  label: string;
  detail: string;
  bg: string;
  color: string;
}

export const getSupportMeta = (support?: ClusterSupport | null): SupportMeta => {
  if (!support) return { label: '—', detail: 'No support data', bg: '#f1f5f9', color: '#64748b' };

  switch (support.state) {
    case 'expired': {
      const ended = formatDate(support.endOfExtendedSupport) || formatDate(support.endOfStandardSupport);
      return {
        label: 'Unsupported',
        detail: ended ? `AWS support ended ${ended}` : 'AWS has ended support for this version',
        bg: '#fee2e2',
        color: '#b91c1c',
      };
    }
    case 'ending': {
      const ended = formatDate(support.endOfExtendedSupport) || formatDate(support.endOfStandardSupport);
      const days = support.daysToExtendedEnd ?? support.daysToStandardEnd;
      return {
        label: 'Ending soon',
        detail: ended
          ? `Support ends ${ended}${days !== null && days !== undefined ? ` (${days} days)` : ''}`
          : 'Support ends soon',
        bg: '#ffedd5',
        color: '#c2410c',
      };
    }
    case 'extended': {
      const ended = formatDate(support.endOfExtendedSupport);
      return {
        label: 'Extended',
        detail: ended ? `Extended support until ${ended}` : 'In extended support',
        bg: '#fef3c7',
        color: '#92400e',
      };
    }
    case 'standard_ending': {
      const ended = formatDate(support.endOfStandardSupport);
      const days = support.daysToStandardEnd;
      return {
        label: 'Ending soon',
        detail: ended
          ? `Standard support ends ${ended}${days !== null && days !== undefined ? ` (${days} days)` : ''}`
          : 'Standard support ends soon',
        bg: '#ffedd5',
        color: '#c2410c',
      };
    }
    case 'standard': {
      const ended = formatDate(support.endOfStandardSupport);
      return {
        // Named for the tier it is in, not "Supported". The counterpart chip reads
        // "Extended", so "Supported" beside it left the reader unable to tell which
        // of the two tiers this cluster was in — the tooltip said "Standard support
        // until ..." while the chip said something else.
        label: 'Standard',
        detail: ended ? `Standard support until ${ended}` : 'Within standard support',
        bg: '#dcfce7',
        color: '#15803d',
      };
    }
    default:
      return { label: 'Unknown', detail: 'Version not in the AWS catalog', bg: '#f1f5f9', color: '#64748b' };
  }
};

interface SupportChipProps {
  support?: ClusterSupport | null;
  size?: 'small' | 'medium';
}

/** The support chip itself: a label, a colour, and the date behind it on hover. */
const SupportChip: React.FC<SupportChipProps> = ({ support, size = 'small' }) => {
  const meta = getSupportMeta(support);
  return (
    <Tooltip title={meta.detail}>
      <Chip
        label={meta.label}
        size={size}
        sx={{
          bgcolor: meta.bg,
          color: meta.color,
          fontWeight: 700,
          fontSize: '0.72rem',
          height: 22,
        }}
      />
    </Tooltip>
  );
};

export default SupportChip;