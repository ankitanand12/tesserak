import React, { useMemo, useState } from 'react';
import {
  Alert,
  Box,
  Button,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  Divider,
  FormControl,
  FormControlLabel,
  Grid,
  IconButton,
  InputLabel,
  MenuItem,
  Paper,
  Select,
  Switch,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableRow,
  TextField,
  Tooltip,
  Typography,
} from '@mui/material';
import AddIcon from '@mui/icons-material/Add';
import CloseIcon from '@mui/icons-material/Close';
import DeleteOutlineIcon from '@mui/icons-material/DeleteOutline';
import { ClusterNodegroup } from './NodeGroupDetailsDialog';
import {
  TAINT_EFFECTS,
  TaintDraft,
  buildNodegroupEditDraft,
  buildNodegroupUpdatePayload,
  isNodegroupEditDirty,
  isReservedTagKey,
  validateNodegroupEditDraft,
  NodeGroupUpdatePayload,
} from './nodegroupEditUtils';

interface Props {
  nodegroup: ClusterNodegroup | null;
  submitting?: boolean;
  onClose: () => void;
  onSave: (nodegroup: ClusterNodegroup, payload: NodeGroupUpdatePayload) => void;
}

const Section: React.FC<{ title: string; children: React.ReactNode; hint?: string }> = ({ title, children, hint }) => (
  <Box>
    <Typography variant="subtitle2" sx={{ fontWeight: 800, color: '#09090b', mb: 0.5 }}>
      {title}
    </Typography>
    {hint && (
      <Typography variant="caption" color="text.secondary" display="block" sx={{ mb: 1 }}>
        {hint}
      </Typography>
    )}
    {children}
  </Box>
);

/** Shared key/value row editor used for labels and tags. */
const KeyValueRows: React.FC<{
  rows: Array<{ key: string; value: string }>;
  onChange: (rows: Array<{ key: string; value: string }>) => void;
  keyPlaceholder?: string;
  valuePlaceholder?: string;
  rowDisabled?: (row: { key: string; value: string }) => boolean;
}> = ({ rows, onChange, keyPlaceholder = 'key', valuePlaceholder = 'value', rowDisabled }) => (
  <TableContainer component={Paper} variant="outlined">
    <Table size="small">
      <TableBody>
        {rows.length === 0 && (
          <TableRow>
            <TableCell>
              <Typography variant="caption" color="text.secondary">
                None.
              </Typography>
            </TableCell>
          </TableRow>
        )}
        {rows.map((row, index) => {
          const disabled = rowDisabled ? rowDisabled(row) : false;
          return (
            <TableRow key={index}>
              <TableCell sx={{ width: '45%' }}>
                <TextField
                  size="small"
                  fullWidth
                  value={row.key}
                  placeholder={keyPlaceholder}
                  disabled={disabled}
                  onChange={(e) => {
                    const next = [...rows];
                    next[index] = { ...next[index], key: e.target.value };
                    onChange(next);
                  }}
                />
              </TableCell>
              <TableCell>
                <TextField
                  size="small"
                  fullWidth
                  value={row.value}
                  placeholder={valuePlaceholder}
                  disabled={disabled}
                  onChange={(e) => {
                    const next = [...rows];
                    next[index] = { ...next[index], value: e.target.value };
                    onChange(next);
                  }}
                />
              </TableCell>
              <TableCell sx={{ width: 48 }}>
                <Tooltip title={disabled ? 'Owned by EKS — cannot be removed' : 'Remove'}>
                  <span>
                    <IconButton
                      size="small"
                      aria-label="Remove row"
                      disabled={disabled}
                      onClick={() => onChange(rows.filter((_, i) => i !== index))}
                    >
                      <DeleteOutlineIcon fontSize="small" />
                    </IconButton>
                  </span>
                </Tooltip>
              </TableCell>
            </TableRow>
          );
        })}
      </TableBody>
    </Table>
  </TableContainer>
);

export const NodeGroupEditDialog: React.FC<Props> = ({ nodegroup, submitting, onClose, onSave }) => {
  const original = useMemo(() => (nodegroup ? buildNodegroupEditDraft(nodegroup) : null), [nodegroup]);
  const [draft, setDraft] = useState(() => (nodegroup ? buildNodegroupEditDraft(nodegroup) : null));

  // Re-seed whenever a different node group is opened.
  const [seedName, setSeedName] = useState(nodegroup?.nodegroupName);
  if (nodegroup && nodegroup.nodegroupName !== seedName) {
    setSeedName(nodegroup.nodegroupName);
    setDraft(buildNodegroupEditDraft(nodegroup));
  }

  if (!nodegroup || !draft || !original) return null;

  const errors = validateNodegroupEditDraft(draft);
  const hasErrors = Object.keys(errors).length > 0;
  const dirty = isNodegroupEditDirty(draft, original);
  const payload = buildNodegroupUpdatePayload(draft, original);

  return (
    <Dialog open={Boolean(nodegroup)} onClose={onClose} maxWidth="md" fullWidth>
      <DialogTitle sx={{ bgcolor: '#09090b', color: '#ffffff', fontWeight: 700, display: 'flex', alignItems: 'center' }}>
        <Box sx={{ flex: 1 }}>Edit Node Group: {nodegroup.nodegroupName}</Box>
        <IconButton onClick={onClose} sx={{ color: '#cbd5e1' }} aria-label="Close edit dialog">
          <CloseIcon />
        </IconButton>
      </DialogTitle>

      <DialogContent sx={{ pt: 2.5, pb: 3, display: 'flex', flexDirection: 'column', gap: 2.5 }}>
        {hasErrors && (
          <Alert severity="error">
            {Object.values(errors).filter(Boolean).join(' ')}
          </Alert>
        )}

        <Alert severity="info">
          EKS applies this asynchronously — you will see "Update started", not "Updated". Watch the update history
          tab for the result.
        </Alert>

        <Divider />

        <Section title="Scaling" hint="min ≤ desired ≤ max. Reducing desired size evicts pods immediately; PodDisruptionBudgets are not respected.">
          <Grid container spacing={1.5}>
            {(['minSize', 'desiredSize', 'maxSize'] as const).map((field) => (
              <Grid item xs={4} key={field}>
                <TextField
                  size="small"
                  fullWidth
                  type="number"
                  label={field === 'minSize' ? 'Min' : field === 'desiredSize' ? 'Desired' : 'Max'}
                  value={draft[field]}
                  onChange={(e) => setDraft({ ...draft, [field]: Number(e.target.value) })}
                  error={Boolean(errors.scaling)}
                />
              </Grid>
            ))}
          </Grid>
        </Section>

        <Section
          title="Kubernetes labels"
          hint="Applied to nodes in this group. Labels added with kubectl directly are invisible to the EKS API and will not be preserved here."
        >
          <KeyValueRows
            rows={draft.labels}
            onChange={(labels) => setDraft({ ...draft, labels })}
            keyPlaceholder="label key"
            valuePlaceholder="value"
          />
          <Button
            size="small"
            startIcon={<AddIcon />}
            sx={{ mt: 1 }}
            onClick={() => setDraft({ ...draft, labels: [...draft.labels, { key: '', value: '' }] })}
          >
            Add label
          </Button>
        </Section>

        <Section title="Kubernetes taints" hint="Taints are updated on running nodes as well as new ones. An empty value is valid.">
          <TableContainer component={Paper} variant="outlined">
            <Table size="small">
              <TableBody>
                {draft.taints.length === 0 && (
                  <TableRow>
                    <TableCell>
                      <Typography variant="caption" color="text.secondary">
                        None.
                      </Typography>
                    </TableCell>
                  </TableRow>
                )}
                {draft.taints.map((taint, index) => (
                  <TableRow key={index}>
                    <TableCell sx={{ width: '35%' }}>
                      <TextField
                        size="small"
                        fullWidth
                        value={taint.key}
                        placeholder="taint key"
                        onChange={(e) => {
                          const next = [...draft.taints];
                          next[index] = { ...next[index], key: e.target.value };
                          setDraft({ ...draft, taints: next });
                        }}
                      />
                    </TableCell>
                    <TableCell sx={{ width: '25%' }}>
                      <TextField
                        size="small"
                        fullWidth
                        value={taint.value}
                        placeholder="value (optional)"
                        onChange={(e) => {
                          const next = [...draft.taints];
                          next[index] = { ...next[index], value: e.target.value };
                          setDraft({ ...draft, taints: next });
                        }}
                      />
                    </TableCell>
                    <TableCell sx={{ width: '32%' }}>
                      <FormControl fullWidth size="small">
                        <InputLabel>Effect</InputLabel>
                        <Select<TaintDraft['effect']>
                          value={taint.effect}
                          label="Effect"
                          onChange={(e) => {
                            const next = [...draft.taints];
                            next[index] = { ...next[index], effect: e.target.value as TaintDraft['effect'] };
                            setDraft({ ...draft, taints: next });
                          }}
                        >
                          {TAINT_EFFECTS.map((effect) => (
                            <MenuItem key={effect} value={effect}>
                              {effect.replace(/_/g, ' ').toLowerCase().replace(/^\w/, (c) => c.toUpperCase())}
                            </MenuItem>
                          ))}
                        </Select>
                      </FormControl>
                    </TableCell>
                    <TableCell sx={{ width: 48 }}>
                      <IconButton
                        size="small"
                        aria-label="Remove taint"
                        onClick={() => setDraft({ ...draft, taints: draft.taints.filter((_, i) => i !== index) })}
                      >
                        <DeleteOutlineIcon fontSize="small" />
                      </IconButton>
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </TableContainer>
          <Button
            size="small"
            startIcon={<AddIcon />}
            sx={{ mt: 1 }}
            onClick={() =>
              setDraft({ ...draft, taints: [...draft.taints, { key: '', value: '', effect: 'NO_SCHEDULE' }] })
            }
          >
            Add taint
          </Button>
        </Section>

        <Section
          title="Update configuration"
          hint="Controls how many nodes EKS replaces during a version or AMI update."
        >
          <Grid container spacing={1.5} alignItems="center">
            <Grid item xs={4}>
              <FormControl fullWidth size="small">
                <InputLabel>Measured by</InputLabel>
                <Select
                  value={draft.unavailableMode}
                  label="Measured by"
                  onChange={(e) => setDraft({ ...draft, unavailableMode: e.target.value as 'count' | 'percentage' })}
                >
                  <MenuItem value="count">Node count</MenuItem>
                  <MenuItem value="percentage">Percentage</MenuItem>
                </Select>
              </FormControl>
            </Grid>
            <Grid item xs={4}>
              <TextField
                size="small"
                fullWidth
                type="number"
                label={draft.unavailableMode === 'count' ? 'Max unavailable' : 'Max unavailable %'}
                value={draft.unavailableMode === 'count' ? draft.maxUnavailable : draft.maxUnavailablePercentage}
                onChange={(e) =>
                  setDraft(
                    draft.unavailableMode === 'count'
                      ? { ...draft, maxUnavailable: Number(e.target.value) }
                      : { ...draft, maxUnavailablePercentage: Number(e.target.value) }
                  )
                }
              />
            </Grid>
            <Grid item xs={4}>
              <FormControl fullWidth size="small">
                <InputLabel>Update strategy</InputLabel>
                <Select
                  value={draft.updateStrategy}
                  label="Update strategy"
                  onChange={(e) => setDraft({ ...draft, updateStrategy: e.target.value as 'DEFAULT' | 'MINIMAL' })}
                >
                  <MenuItem value="DEFAULT">Default</MenuItem>
                  <MenuItem value="MINIMAL">Minimal</MenuItem>
                </Select>
              </FormControl>
            </Grid>
          </Grid>
        </Section>

        <Section
          title="Node auto repair"
          hint="Requires the eks-node-monitoring-agent add-on, and is not available for Windows nodes."
        >
          <FormControlLabel
            control={
              <Switch
                checked={draft.nodeRepairEnabled}
                onChange={(e) => setDraft({ ...draft, nodeRepairEnabled: e.target.checked })}
              />
            }
            label={draft.nodeRepairEnabled ? 'Enabled' : 'Disabled'}
          />
        </Section>

        <Section title="Tags" hint="Tags on the node group resource only — they do not propagate to the EC2 instances. eks:* keys are owned by EKS.">
          <KeyValueRows
            rows={draft.tags}
            onChange={(tags) => setDraft({ ...draft, tags })}
            keyPlaceholder="tag key"
            valuePlaceholder="value"
            rowDisabled={(row) => isReservedTagKey(row.key)}
          />
          <Button
            size="small"
            startIcon={<AddIcon />}
            sx={{ mt: 1 }}
            onClick={() => setDraft({ ...draft, tags: [...draft.tags, { key: '', value: '' }] })}
          >
            Add tag
          </Button>
        </Section>

        <Alert severity="warning">
          <strong>Cannot be changed on an existing node group:</strong> subnets, instance types, capacity type, disk
          size, AMI type and node role. Changing any of these requires creating a new node group and draining this
          one.
        </Alert>
      </DialogContent>

      <DialogActions sx={{ px: 3, pb: 2.5 }}>
        <Button onClick={onClose} disabled={submitting}>
          Cancel
        </Button>
        <Button
          variant="contained"
          disabled={submitting || !dirty || hasErrors}
          onClick={() => onSave(nodegroup, payload)}
        >
          {submitting ? 'Saving...' : 'Save Changes'}
        </Button>
      </DialogActions>
    </Dialog>
  );
};

export default NodeGroupEditDialog;