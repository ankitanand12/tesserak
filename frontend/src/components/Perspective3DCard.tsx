import React from 'react';
import { Box, SxProps, Theme } from '@mui/material';

interface Perspective3DCardProps {
  children: React.ReactNode;
  perspective?: number;
  baseRotateX?: number;
  baseRotateY?: number;
  hoverLiftZ?: number;
  backingPlane?: boolean;
  flattenOnFocus?: boolean;
  sx?: SxProps<Theme>;
  elevationColor?: string;
}

// Cobalt panel: the 3D extrusion is retired. The spatial props are kept so every
// call site keeps working; the panel is a hairline-edged paper surface cut on two
// opposite corners, quiet on hover.
export const Perspective3DCard: React.FC<Perspective3DCardProps> = ({
  children,
  sx,
}) => {
  return (
    <Box
      className="cut-panel"
      sx={{
        position: 'relative',
        zIndex: 0,
        height: '100%',
        background: '#ffffff',
        border: '1px solid var(--color-rule)',
        borderRadius: 'var(--radius-card)',
        boxShadow: 'var(--shadow-card)',
        transition: 'border-color 120ms cubic-bezier(0.16, 1, 0.3, 1)',
        '&:hover': {
          borderColor: 'var(--color-rule-2)',
        },
        ...sx,
      }}
    >
      {children}
    </Box>
  );
};

export default Perspective3DCard;
