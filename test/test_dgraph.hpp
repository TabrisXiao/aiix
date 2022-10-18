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
        runtimelog_trace()<<"vertex::attachTo: out going edge number of the vertex is wrong!\n";
        return 1;
    }
    v2.attachFrom(e1, e2);
    if (v2.getInEdges().size() != 2 || e1.getReceiver()== nullptr)
    {
        runtimelog_trace()<<"vertex::attachFrom: incoming edge number of the vertex is wrong!\n";
        return 1;
    }
    v1.detach();
    if (v1.getOutEdges().size() != 0)
    {
        runtimelog_trace()<<"vertex::detach: failed on detaching the vertex from edges!\n";
        return 1;
    }
    else if (e1.getSender() != nullptr)
    {
        runtimelog_trace()<<"vertex::detach: failed on cleaning the edge attachment info!\n";
        return 1;
    }
    return 0;
}

bool test_module(){
    dummyModule m1, m2;
    dvalue<int> v1(137);
    float pi6 = 3.14159;
    dvalue<float> v2(pi6);
    auto vptr1 = m1.handle(v1);
    auto vptr2 = m1.handle(v2);
    if(vptr1->data() != 137 || vptr2->data() != pi6){
        runtimelog_trace()<<"module::handle: the handled ptr returns incorrect data!\n";
        runtimelog_trace()<<" input/return : "<<137 << " : " <<vptr1->data()<<std::endl;
        runtimelog_trace()<<" input/return : "<<pi6<< " : " <<vptr2->data()<<std::endl;
        return 1;
    }
    return 0;
}

#endif