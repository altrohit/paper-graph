import React, { useEffect, useRef, useState } from 'react';
import GraphView from './components/GraphView';
import { Search, Layers, ChevronRight } from 'lucide-react';

const API_BASE = import.meta.env.VITE_API_BASE || "";

function App() {
  const [data, setData] = useState({ nodes: [], links: [] });
  const [selectedPaper, setSelectedPaper] = useState(null);
  const [searchTerm, setSearchTerm] = useState('');
  const [loading, setLoading] = useState(false);
  const [depth, setDepth] = useState(1);
  const requestSeq = useRef(0);
  const pollTimer = useRef(null);

  const clearPoll = () => {
    if (pollTimer.current) {
      clearTimeout(pollTimer.current);
      pollTimer.current = null;
    }
  };

  useEffect(() => () => {
    requestSeq.current += 1;
    clearPoll();
  }, []);

  const fetchGraph = async (doi, currentDepth = 1, pollCount = 0) => {
    clearPoll();
    const seq = ++requestSeq.current;
    if (pollCount === 0) setLoading(true);
    try {
      // If it looks like a full URL, we might need to handle it carefully
      // The backend normalize_doi should handle it, but we'll try to keep it clean
      const response = await fetch(`${API_BASE}/api/graph?doi=${encodeURIComponent(doi)}&depth=${currentDepth}`);

      if (!response.ok) {
        throw new Error(`Failed to fetch graph: ${response.status}`);
      }

      const json = await response.json();
      if (seq !== requestSeq.current) return;

      if (json && json.nodes) {
        setData(json);
        // Auto-select the searched paper if it exists
        const mainNode = json.nodes.find(n => n.type === 'main');
        if (mainNode) {
          if (pollCount === 0) setSelectedPaper(mainNode);
          else setSelectedPaper(prev => prev ?? mainNode);
        }

        // Stale/partial graphs are revalidated in the background on the server.
        // Poll a few times so the cached view fills in without another click.
        if ((json.partial || json.stale) && pollCount < 6) {
          pollTimer.current = setTimeout(() => {
            if (seq === requestSeq.current) {
              fetchGraph(doi, currentDepth, pollCount + 1);
            }
          }, 1500);
        }
      } else {
        setData({ nodes: [], links: [] });
      }
    } catch (error) {
      if (seq !== requestSeq.current) return;
      console.error("Error fetching graph:", error);
      setData({ nodes: [], links: [] });
      if (pollCount === 0) {
        alert("Paper not found or error fetching data. Please check the DOI format.");
      }
    } finally {
      if (seq === requestSeq.current) setLoading(false);
    }
  };

  const handleSearch = (e) => {
    e.preventDefault();
    if (searchTerm) fetchGraph(searchTerm, depth);
  };

  const handleNodeClick = (node) => {
    setSelectedPaper(node);
  };

  return (
    <div className="h-screen w-screen flex bg-background overflow-hidden font-sans">
      {/* Sidebar for Details */}
      <div className={`fixed right-0 top-0 h-full w-80 glass z-20 transition-transform duration-300 ${selectedPaper ? 'translate-x-0' : 'translate-x-full'}`}>
        {selectedPaper && (
          <div className="p-6 flex flex-col h-full overflow-y-auto">
            <button
              onClick={() => setSelectedPaper(null)}
              className="absolute top-4 right-4 p-2 hover:bg-white/10 rounded-full transition-colors"
            >
              <ChevronRight className="w-5 h-5 text-gray-400" />
            </button>
            <h2 className="text-xl font-bold mb-2 pr-6 leading-tight text-white">{selectedPaper.title}</h2>
            <div className="flex items-center gap-2 text-sm text-gray-400 mb-6">
              <span>{selectedPaper.year}</span>
              <span>•</span>
              <span className="truncate">{selectedPaper.authors}</span>
            </div>

            <div className="space-y-4">
              <button
                onClick={() => fetchGraph(selectedPaper.id, depth)}
                className="w-full py-3 bg-primary/20 hover:bg-primary/30 border border-primary/30 rounded-lg text-primary text-sm font-medium transition-all"
              >
                Expand Network
              </button>
            </div>
          </div>
        )}
      </div>

      {/* Main Graph Area */}
      <div className="flex-1 relative">
        <div className="absolute top-8 left-8 z-10 space-y-4 max-w-md w-full">
          <h1 className="text-2xl font-bold tracking-tight bg-gradient-to-r from-blue-400 to-purple-500 bg-clip-text text-transparent">
            Research Paper Explorer
          </h1>

          <form onSubmit={handleSearch} className="relative group">
            <input
              type="text"
              placeholder="Paste DOI or arXiv link..."
              className="w-full px-5 py-4 pl-12 glass rounded-2xl focus:outline-none focus:ring-2 focus:ring-primary/50 transition-all placeholder:text-gray-500 text-white"
              value={searchTerm}
              onChange={(e) => setSearchTerm(e.target.value)}
            />
            <Search className="absolute left-4 top-1/2 -translate-y-1/2 w-5 h-5 text-gray-400 group-focus-within:text-primary transition-colors" />
          </form>

          <div className="flex items-center gap-4">
            <div className="flex items-center gap-3 glass px-4 py-2 rounded-full border-none text-xs text-gray-300">
              <Layers className="w-4 h-4 text-primary" />
              <span>Depth: {depth}</span>
              <input
                type="range" min="1" max="2" step="1"
                value={depth}
                onChange={(e) => setDepth(parseInt(e.target.value))}
                className="w-20 h-1 accent-primary bg-white/10 rounded-lg appearance-none cursor-pointer"
              />
            </div>
            {loading && (
              <div className="animate-spin rounded-full h-4 w-4 border-2 border-primary border-t-transparent"></div>
            )}
          </div>
        </div>

        <GraphView data={data} onNodeClick={handleNodeClick} />
      </div>
    </div>
  );
}

export default App;
