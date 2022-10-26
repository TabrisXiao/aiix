
#ifndef DTREE_H
#define DTREE_H
#include <vector>
#include <iostream>
#include <queue>
#include <stack>

#include "dgraph/include/dgraph.hpp"
namespace dgl
{
    class node : public vertex
    {
    public:
        node() = default;
        virtual ~node()
        {
            auto edges = getOutEdges();
            for (auto e : edges)
            {
                delete e;
            }
        }
        // link to a node, the level of the linked node will be set as this->level+1;
        // the linkTo function will create a new edge linking to the target node.
        template<typename N1, typename N2, typename ...Ns>
        void linkTo(N1& n1, N2 &n2, Ns &...args)
        {
            linkTo<N1>(n1);
            return linkTo<N2, Ns...>(n2, args...);
        }
        template<typename N1>
        void linkTo(N1& n)
        {
            auto ed = new edge();
            ed->connect(*this, n);
            n.setLevel(level + 1);
            nextLeafIndex = 0;
        }

        // deep first walk through all the node
        // fstart stands for the callalbe should be run when walk into a node at the first time
        // and the fend stands for the callable should be ran at the last access the node in the walk.
        template <typename callable1, typename callable2>
        void DFWalk(callable1 &fstart, callable2 &fend)
        {
            std::stack<node *> st;
            st.push(this);
            while (st.size())
            {
                auto n1 = st.top();
                if(!(n1->isExplored())) {
                    fstart(n1);
                    n1->setExplored(true);
                }
                auto child_node = n1->nextLeaf();
                if (child_node != nullptr)
                {
                    st.push(child_node);
                    continue;
                }
                fend(n1);
                n1->setExplored(false);
                st.pop();
            }
            return;
        }

        // get the next child node
        node *nextLeaf()
        {
            auto buf = getOutEdges();
            if (nextLeafIndex >= buf.size())
            {
                nextLeafIndex = 0;
                return nullptr;
            }
            return dynamic_cast<node *>(buf[nextLeafIndex++]->getReceiver());
        }

        void setLevel(uint64_t lv) { level = lv; }
        bool hasLeaf(){
            if(getOutEdges().size()==0) return false;
            return true;
        }

        uint64_t level = 0;

    private:
        // this pointer is used internal for
        uint64_t nextLeafIndex = 0;
    };
}

#endif