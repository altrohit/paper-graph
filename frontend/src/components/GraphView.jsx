import React, { useCallback, useRef } from 'react';
import ForceGraph2D from 'react-force-graph-2d';

const GraphView = ({ data, onNodeClick }) => {
    const fgRef = useRef();

    const handleNodeClick = useCallback((node) => {
        // Center at node
        fgRef.current.centerAt(node.x, node.y, 400);
        fgRef.current.zoom(2, 400);
        onNodeClick(node);
    }, [onNodeClick]);

    return (
        <div className="w-full h-full graph-container">
            <ForceGraph2D
                ref={fgRef}
                graphData={data}
                nodeLabel="title"
                nodeColor={node => {
                    if (node.type === 'main') return '#3b82f6';
                    return '#64748b';
                }}
                nodeRelSize={6}
                linkDirectionalParticles={1}
                linkDirectionalParticleSpeed={() => 0.005}
                linkColor={link => link.type === 'referencing' ? 'rgba(248, 113, 113, 0.35)' : 'rgba(96, 165, 250, 0.35)'}
                linkWidth={1}
                backgroundColor="#0a0a0b"
                onNodeClick={handleNodeClick}
            />
        </div>
    );
};

export default GraphView;
