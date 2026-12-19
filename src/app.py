import dash
from dash import dcc, html, dash_table
from dash.dependencies import Input, Output, State
import plotly.graph_objs as go
import networkx as nx

from src.database import PaperDatabase
from src.api_client import PaperAPIClient
from src.paper_graph import PaperGraph
from src.utils import normalize_doi

class PaperExplorerApp:
    def __init__(self):
        # Initialize components
        self.db = PaperDatabase()
        self.api_client = PaperAPIClient()
        self.paper_graph = PaperGraph()

        # Create Dash app with Bootstrap for better styling
        self.app = dash.Dash(__name__, external_stylesheets=[
            'https://cdn.jsdelivr.net/npm/bootstrap@5.1.3/dist/css/bootstrap.min.css'
        ])
        self._create_layout()
        self._register_callbacks()

    def _create_layout(self):
        """
        Create the layout for the Dash application
        """
        self.app.layout = html.Div([
            # Header
            html.H1("Research Paper Explorer", className="text-center my-4"),
            
            # Search Section
            html.Div([
                html.Div([
                    dcc.Input(
                        id='paper-search-input', 
                        type='text', 
                        placeholder='Enter DOI or search terms',
                        className='form-control me-2'
                    ),
                    html.Button(
                        'Search', 
                        id='search-button', 
                        className='btn btn-primary',
                        n_clicks=0
                    )
                ], className='d-flex justify-content-center mb-4'),
            ], className='container'),
            
            # Results Section
            html.Div([
                dash_table.DataTable(
                    id='search-results-table',
                    columns=[
                        {'name': 'Title', 'id': 'title'},
                        {'name': 'Authors', 'id': 'authors'},
                        {'name': 'Year', 'id': 'year'},
                        {'name': 'Field', 'id': 'field'}
                    ],
                    style_table={'overflowX': 'auto'},
                    row_selectable='single',
                    selected_rows=[]
                ),
                html.Div(id='paper-details', className='paper-details'),
                dcc.Graph(id='paper-network-graph')
            ], className='container')
        ], className='app-container')

    def _register_callbacks(self):
        """
        Register callbacks for the Dash application
        """
        @self.app.callback(
            [Output('search-results-table', 'data'),
            Output('paper-details', 'children'),
            Output('paper-network-graph', 'figure')],
            [Input('search-button', 'n_clicks')],
            [State('paper-search-input', 'value')]
        )
        def update_output(n_clicks, search_term):
            if n_clicks is None or not search_term:
                return [], "", go.Figure()

            print(f"Searching for: {search_term}")
            
            # Normalize DOI
            search_term = normalize_doi(search_term)
            print(f"Normalized DOI: {search_term}")

            # Step 1: Fetch paper details from database
            paper_data = self.db.get_paper_by_doi(search_term)

            # Step 2: If not found, fetch from API
            if not paper_data:
                print("Paper not found in database. Fetching from API...")
                paper_data = self.api_client.fetch_paper_by_doi(search_term)

                if not paper_data:
                    print("Error: Could not fetch paper data from API")
                    return [], "Error: Paper not found", go.Figure()

                # Store the fetched paper
                self.db.upsert_paper(paper_data)

            print(f"Paper found: {paper_data['title']}")

            # Step 3: Build the graph
            print(f"Building graph for DOI: {search_term}")
            self.paper_graph.build_graph(paper_data)

            if not self.paper_graph.graph or len(self.paper_graph.graph.nodes) == 0:
                print("Error: Graph is empty after build_graph call")
                return [], "Error: Graph could not be built", go.Figure()

            graph_figure = self._convert_graph_to_plotly(self.paper_graph.graph)

            # Step 4: Display paper details and update search results table
            details = [
                html.H3(paper_data['title']),
                html.P(f"Authors: {', '.join(paper_data['authors'])}"),
                html.P(f"Year: {paper_data['year']}"),
            ]

            table_data = [{
                'doi': search_term,
                'title': paper_data['title'],
                'authors': ', '.join(paper_data['authors']),
                'year': paper_data['year'],
            }]

            return table_data, details, graph_figure


    def _convert_graph_to_plotly(self, nx_graph):
        pos = nx.spring_layout(nx_graph)
        
        # Node traces grouped by type for different styling
        node_traces = []
        types = {
            'main': {'color': 'green', 'size': 20, 'name': 'Main Paper'},
            'cited': {'color': 'blue', 'size': 12, 'name': 'Cited by Main'},
            'referencing': {'color': 'red', 'size': 12, 'name': 'Cites Main'}
        }

        for node_type, style in types.items():
            node_x, node_y = [], []
            node_text = []
            for node, data in nx_graph.nodes(data=True):
                if data.get('type') == node_type:
                    x, y = pos[node]
                    node_x.append(x)
                    node_y.append(y)
                    node_text.append(f"{data.get('title', 'Unknown')}<br>DOI: {node}")
            
            if node_x:
                node_traces.append(go.Scatter(
                    x=node_x, y=node_y,
                    mode='markers',
                    name=style['name'],
                    hoverinfo='text',
                    text=node_text,
                    marker=dict(
                        color=style['color'],
                        size=style['size'],
                        line_width=2
                    )
                ))

        # Edge traces grouped by color/type
        edge_traces = []
        edge_styles = {
            'blue': {'color': 'rgba(0,0,255,0.3)', 'name': 'Cited Connection'},
            'red': {'color': 'rgba(255,0,0,0.3)', 'name': 'Referencing Connection'}
        }

        for color, style in edge_styles.items():
            edge_x, edge_y = [], []
            for u, v, data in nx_graph.edges(data=True):
                if data.get('color') == color:
                    x0, y0 = pos[u]
                    x1, y1 = pos[v]
                    edge_x.extend([x0, x1, None])
                    edge_y.extend([y0, y1, None])
            
            if edge_x:
                edge_traces.append(go.Scatter(
                    x=edge_x, y=edge_y,
                    line=dict(width=1, color=style['color']),
                    hoverinfo='none',
                    mode='lines',
                    name=style['name']
                ))

        fig = go.Figure(data=edge_traces + node_traces,
                        layout=go.Layout(
                            showlegend=True,
                            hovermode='closest',
                            margin=dict(b=20, l=5, r=5, t=40),
                            xaxis=dict(showgrid=False, zeroline=False, showticklabels=False),
                            yaxis=dict(showgrid=False, zeroline=False, showticklabels=False),
                            template="plotly_white",
                            title="Interactive Paper Network"
                        ))
        return fig

    def run(self, debug=True):
        self.app.run(debug=debug)