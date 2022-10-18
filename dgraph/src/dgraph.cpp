
#ifndef DGRPAH_LIB
#define DGRPAH_LIB
#include <stdarg.h>
#include <vector>
#include <memory>
#include <iostream>
#include <algorithm>
#include <queue>
#include "dgraph/include/dgraph.hpp"

// directed graph
namespace dgl
{
    /*
    template <typename... ARGS>
    void vertex::attachTo(ARGS &...args)
    {
        auto edges = {&args...};
        for (auto e : edges)
        {
            outEdges.push_back(e);
            e->attachFrom(*this);
        }
    }

    template <typename... ARGS>
    void vertex::attachFrom(ARGS &...args)
    {
        auto edges = {&args...};
        for (auto e : edges)
        {
            inEdges.push_back(e);
            e->attachTo(*this);
        }
    }
    */

    void vertex::detach()
    {
        for (auto e : inEdges)
        {
            e->vertexTo = nullptr;
        }
        inEdges.swap(std::vector<edge *>());
        for (auto e : outEdges)
        {
            e->vertexFrom = nullptr;
        }
        outEdges.swap(std::vector<edge *>());
    }

    void edge::connect(vertex &vfrom, vertex &vto)
    {
        attachTo(vto);
        attachFrom(vfrom);
        vto.attachFrom(*this);
        vfrom.attachTo(*this);
    }

    template <typename callable>
    void dgraph::walk(callable &fn)
    {
        // the callable function should return a bool to indicate
        // if the walk should be stopped or not (true for stop)
        if (entry_vertex == nullptr)
            return;
        std::vector<vertex *> vertice_buffer;

        std::queue<vertex *> _vq;
        _vq.push(entry_vertex);
        while (_vq.size())
        {
            auto v = _vq.front();
            _vq.pop();
            if (fn(v))
                break;
            vertice_buffer.push_back(v);
            auto edges = v->getOutEdges();
            for (auto &e : edges)
            {
                if (auto vn = e->getReceiver())
                {
                    if (!(vn->bExplored))
                    {
                        _vq.push(vn);
                        vn->bExplored = 1;
                    }
                }
            }
        }
        for (auto &v : vertice_buffer)
        {
            v->reset();
        }
    }
    bool module::isReady()
    {
        if (bReady)
            return 1;
        auto inputs = getInEdges();
        for (auto &e : inputs)
        {
            bReady = bReady && reinterpret_cast<value *>(e->instance)->isReady();
        }
        return bReady;
    }
}
#endif