import React from 'react';
import { Box, Typography } from '@mui/material';
import { PieChart, Pie, Cell } from 'recharts';

interface ClusterHealthProps {
  data: Array<{
    name: string;
    value: number;
    [key: string]: string | number;
  }>;
}

// Cobalt semantic status colors (tokens.css: --color-success / --color-warning / --color-error)
const COLORS = ['#21763c', '#c47d04', '#be2323'];

const ClusterHealth: React.FC<ClusterHealthProps> = ({ data }) => {
  const total = data.reduce((sum, item) => sum + item.value, 0);
  const chartData =
    total > 0 ? data : [{ name: 'Empty', value: 1 }];

  return (
    <Box
      sx={{
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'space-between',
        gap: 2,
        pt: 0.5,
      }}
    >
      <Box sx={{ width: 132, height: 132, flexShrink: 0, position: 'relative' }}>
        <PieChart width={132} height={132}>
          <Pie
            data={chartData}
            cx="50%"
            cy="50%"
            innerRadius={40}
            outerRadius={56}
            paddingAngle={total > 0 ? 4 : 0}
            dataKey="value"
            stroke="none"
          >
            {chartData.map((_, index) => (
              <Cell
                key={`cell-${index}`}
                fill={total > 0 ? COLORS[index % COLORS.length] : '#e3e8ef'}
              />
            ))}
          </Pie>
        </PieChart>
        <Box
          sx={{
            position: 'absolute',
            inset: 0,
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
            pointerEvents: 'none',
          }}
        >
          <Typography
          variant="subtitle1"
          sx={{ fontWeight: 600, fontFamily: '"Familjen Grotesk", system-ui, sans-serif', fontVariantNumeric: 'tabular-nums', color: 'text.primary' }}
        >
            {total}
          </Typography>
        </Box>
      </Box>

      <Box sx={{ display: 'flex', flexDirection: 'column', gap: 1.25, flexGrow: 1 }}>
        {data.map((entry, index) => (
          <Box key={entry.name} sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
            <Box
              sx={{
                width: 10,
                height: 10,
                bgcolor: COLORS[index % COLORS.length],
                borderRadius: '50%',
                flexShrink: 0,
              }}
            />
            <Typography variant="body2" sx={{ fontWeight: 500, color: 'text.primary', fontVariantNumeric: 'tabular-nums' }}>
              {entry.name}: <strong>{entry.value}</strong>
            </Typography>
          </Box>
        ))}
      </Box>
    </Box>
  );
};

export default ClusterHealth;
