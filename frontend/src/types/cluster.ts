/** Where a cluster's Kubernetes version sits in its AWS support window.
 *  Optional: a payload cached before the field existed simply has no support
 *  state, and the column renders an em dash rather than guessing. */
export interface ClusterSupport {
    /** standard | standard_ending | extended | ending | expired | unknown */
    state: string;
    version?: string | null;
    endOfStandardSupport?: string | null;
    endOfExtendedSupport?: string | null;
    daysToStandardEnd?: number | null;
    daysToExtendedEnd?: number | null;
}

export interface Cluster {
    name: string;
    status: string;
    accountId: string;
    region: string;
    version: string;
    endpoint: string | null;
    stateStatus: 'synced' | 'in_sync' | 'differences_found' | 'missing_local' | 'unknown' | 'deleted';
    stateDifferences?: string[];
    createdAt: string;
    deletedAt?: string | null;
    deletedBy?: 'aws-console' | 'tool' | null;
    support?: ClusterSupport | null;
}

export interface ClusterState {
    status: string;
    differences: string[];
    needsSync: boolean;
}

export interface CreateClusterForm {
    name: string;
    region: string;
    nodeGroupName: string;
    instanceType: string;
    desiredNodes: number;
    minNodes: number;
    maxNodes: number;
}
