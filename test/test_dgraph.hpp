#ifndef test_graph_hpp
#define test_graph_hpp
#include "dgraph/include/dgraph.hpp"
#include "logging/logging.hpp"
using namespace dgl;

// a basic test for dgraph

bool test_vertex_edge()
{
    vertex v1, v2;
    edge e1, e2;
    v1.attachTo(e1, e2);
    if (v1.getOutEdges().size() != 2 || e1.getSender()== nullptr)
    {
        runtimelog_error()<<"vertex::attachTo: out going edge number of the vertex is wrong!\n";
        return 1;
    }
    v2.attachFrom(e1, e2);
    if (v2.getInEdges().size() != 2 || e1.getReceiver()== nullptr)
    {
        runtimelog_error()<<"vertex::attachFrom: incoming edge number of the vertex is wrong!\n";
        return 1;
    }
    v1.detach();
    if (v1.getOutEdges().size() != 0)
    {
        runtimelog_error()<<"vertex::detach: failed on detaching the vertex from edges!\n";
        return 1;
    }
    else if (e1.getSender() != nullptr)
    {
        runtimelog_error()<<"vertex::detach: failed on cleaning the edge attachment info!\n";
        return 1;
    }
    runtimelog_trace()<<"passed the test---\n";
    return 0;
}



#endif