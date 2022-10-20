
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

    
} // namespace dgl

namespace mpl
{
    bool module::isReady()
    {
        auto inputs = getInEdges();
        if(inputs.size()==0) return 1;
        bReady = 1;
        for (auto e : inputs)
        {

            if(! dynamic_cast<value *>(e)->isReady()){
                bReady = 0;
                break;
            }
        }
        return bReady;
    }
} // namespace mpl
#endif