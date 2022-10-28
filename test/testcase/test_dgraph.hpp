#ifndef test_graph_hpp
#define test_graph_hpp
#include "dgraph/include/dgraph.hpp"
#include "dgraph/include/tree.hpp"
#include "logging/logging.hpp"
using namespace dgl;

// a basic test for dgraph

bool test_vertex_edge()
{
    vertex v1, v2;
    auto v = v1.getOutEdges();
    edge e1, e2;
    v1.attachTo(e1, e2);
    if (v1.getOutEdges().size() != 2 || e1.getSender() == nullptr)
    {
        runtimelog_error() << "vertex::attachTo: out going edge number of the vertex is wrong!\n";
        return 1;
    }
    v2.attachFrom(e1, e2);
    if (v2.getInEdges().size() != 2 || e1.getReceiver() == nullptr)
    {
        runtimelog_error() << "vertex::attachFrom: incoming edge number of the vertex is wrong!\n";
        return 1;
    }
    v1.detach();
    if (v1.getOutEdges().size() != 0)
    {
        runtimelog_error() << "vertex::detach: failed on detaching the vertex from edges!\n";
        return 1;
    }
    else if (e1.getSender() != nullptr)
    {
        runtimelog_error() << "vertex::detach: failed on cleaning the edge attachment info!\n";
        return 1;
    }
    runtimelog_trace() << "passed the test---\n";
    return 0;
}

class test_node : public node
{
public:
    test_node(std::string id) : _id(id) {}
    void print_start() { std::cout << "node ID: " << _id << ", level: " << level << " {"<<std::endl; }
    void print_end() { std::cout << "}"<<std::endl; }
    std::string _id;
};

bool test_tree()
{
    test_node n1("A"), n2("B"), n3("C"), n4("D");
    n1.addChild(n2,n3);
    n2.addChild(n4);
    const int nnodes = 4;
    std::string order[nnodes] = {"D", "B", "C", "A"};
    int icount = 0;
    n1.DFWalk(
        [](node *n)
              {
        auto ptr = dynamic_cast<test_node*>(n);
        if(glogger.verbose_level == logger::eTrace) ptr->print_start();
         },
        [&order, &icount](node *n)
              {
        auto ptr = dynamic_cast<test_node*>(n);
        if(order[icount]!=ptr->_id)runtimelog_error()<<"walking order error: expecting/return ID: "
        <<order[icount]<<" : "<<ptr->_id<<std::endl;
        if(glogger.verbose_level == logger::eTrace) ptr->print_end();
        icount++;
        });
    runtimelog_trace() << "passed the test---\n";
    return 0;
}

#endif